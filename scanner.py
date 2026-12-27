import json
import math
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import wallet_history_validation as whv

from confluence_engine import build_confluence
from futures_pre_pump_engine import score_candidate as score_pre_pump_candidate
from trade_readiness import build as build_trade_readiness
from risk_engine import evaluate as evaluate_risk, filter_plans as filter_risk_plans
from paper_trading import update as update_paper_trading, open_positions_for_monitoring
from execution_safety import paper_trading_enabled as _paper_trading_enabled
from wallet_intel_gate import (
    DISTRIBUTION_STATES,
    build_profile_index,
    calibration_signature,
    load_performance_memory,
    load_signal_profiles,
    lookup_calibration,
    meaningful_wallet_intel,
    profile_component,
    rows_for_symbol,
    wallet_identity,
)

CMC_API_KEY = os.environ.get("CMC_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


def paper_trading_is_enabled(value=None):
    """Require explicit opt-in and both emergency-stop controls to be released."""
    if value is not None and str(value).strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    return _paper_trading_enabled()

BASE_CMC = "https://pro-api.coinmarketcap.com"
BASE_BINANCE = "https://api.binance.com"
BASE_BINANCE_FUTURES = "https://fapi.binance.com"
BASE_BYBIT = "https://api.bybit.com"
BASE_GATE = "https://api.gateio.ws"
HISTORY_FILE = Path("volume_history.json")

STABLE_SYMBOLS = {
    "USDT", "USDC", "DAI", "FDUSD", "USDE", "USD1", "TUSD", "USDD",
    "PYUSD", "FRAX", "LUSD", "USDP", "GUSD", "EURC", "EURT", "RLUSD",
}

TOKENIZED_MARKER_NAMES = (
    "tokenized", "tokenised", "bstock", "bstocks", "xstock",
    "etf token", "wrapped stock", "stock token",
)

NON_CRYPTO_MARKER_NAMES = (
    "global dollar", "digital dollar", "dollar", "stables",
    "stablecoin", "stable coin", "euro coinvertible",
    "gold", "pax gold", "tether gold", "tokenized gold", "gold-backed",
    "gold backed", "tokenized commodity", "tokenised commodity", "commodity-backed",
)

NON_CRYPTO_SYMBOLS = {
    "USDG", "U", "EUSX", "USDSUI", "FIDD", "EURCV", "PAXG", "XAUT",
    "KAU", "DGX",
}


def is_primary_crypto_asset(coin):
    symbol = str(coin.get("symbol") or "").upper()
    name = str(coin.get("name") or "").lower()
    if symbol in STABLE_SYMBOLS or symbol in NON_CRYPTO_SYMBOLS:
        return False
    if any(marker in name for marker in TOKENIZED_MARKER_NAMES):
        return False
    if any(marker in name for marker in NON_CRYPTO_MARKER_NAMES):
        return False
    return True


CMC_HEADERS = {
    "X-CMC_PRO_API_KEY": CMC_API_KEY,
    "Accepts": "application/json",
}

session = requests.Session()
session.headers.update({"User-Agent": "fil-before-pump/2.0"})


def get_json(url, params=None, headers=None, timeout=30):
    r = session.get(url, params=params, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.json()


def cmc(endpoint, params=None):
    return get_json(BASE_CMC + endpoint, params=params, headers=CMC_HEADERS, timeout=60)


def get_market():
    return cmc(
        "/v1/cryptocurrency/listings/latest",
        {"start": 1, "limit": 300, "convert": "USD"},
    )["data"]


def load_history():
    if not HISTORY_FILE.exists():
        return {}
    try:
        return json.loads(HISTORY_FILE.read_text())
    except Exception:
        return {}


WALLET_RADAR_FILE = Path("wallet_radar.json")


def load_wallet_radar():
    if not WALLET_RADAR_FILE.exists():
        return {}
    try:
        data = json.loads(WALLET_RADAR_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as e:
        print(f"wallet radar load warning: {e}")
        return {}


def _wallet_identity(wallet, chain=None):
    """Return a stable wallet identity while preserving chain when known."""
    return wallet_identity(wallet, chain)


def apply_wallet_radar_signals(result, radar):
    """Attach >=$5K radar evidence without scoring it separately.

    Scoring is centralized later in wallet_conviction_signals() so the same
    wallet is not rewarded repeatedly by Radar, Quality and Clustering.
    """
    symbol = str(result.get("symbol") or "").upper()
    if not symbol or not radar:
        return
    active_states = {"holding", "trimmed", "holding_unknown_balance"}
    matching = []
    for key, row in radar.items():
        if not isinstance(row, dict) or not row.get("wallet"):
            continue
        assets = row.get("assets") or {}
        if symbol not in {str(x).upper() for x in assets}:
            continue
        state = str((row.get("position_states") or {}).get(symbol) or "unknown")
        performance = row.get("performance") or {}
        observed = int(performance.get("observed_opportunities") or 0)
        rate = performance.get("pre_pump_win_rate")
        try:
            rate_num = float(rate) if rate is not None else None
        except (TypeError, ValueError):
            rate_num = None
        proven = observed >= 3 and rate_num is not None and rate_num >= 60.0
        matching.append({
            "wallet": str(row.get("wallet")),
            "chain": row.get("chain"),
            "identity": _wallet_identity(row.get("wallet"), row.get("chain")),
            "state": state,
            "active": state in active_states,
            "proven": proven,
            "qualified_buy_usd": float(row.get("qualified_buy_usd") or 0),
            "observed_opportunities": observed,
            "pre_pump_win_rate": rate_num,
            "assets_bought": sorted(str(x).upper() for x in assets),
        })
    if not matching:
        return
    active = [x for x in matching if x["active"]]
    proven = [x for x in active if x["proven"]]
    shared = [x for x in active if len(x["assets_bought"]) >= 2]
    exited = [x for x in matching if x["state"] == "exited"]
    trimmed = [x for x in matching if x["state"] == "trimmed"]
    result["radar_wallet_count"] = len(matching)
    result["radar_active_wallet_count"] = len(active)
    result["radar_proven_holding_wallet_count"] = len(proven)
    result["radar_shared_holding_wallet_count"] = len(shared)
    result["radar_exited_wallet_count"] = len(exited)
    result["radar_trimmed_wallet_count"] = len(trimmed)
    result["radar_wallets"] = matching[:25]
    result["radar_proven_wallets"] = proven[:25]
    result["radar_shared_wallets"] = shared[:25]



WALLET_CLUSTERS_FILE = Path("wallet_clusters.json")

def load_wallet_clusters():
    if not WALLET_CLUSTERS_FILE.exists():
        return {"assets": {}, "pairs": []}
    try:
        data = json.loads(WALLET_CLUSTERS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"assets": {}, "pairs": []}
    except Exception as e:
        print(f"wallet clusters load warning: {e}")
        return {"assets": {}, "pairs": []}

def apply_wallet_cluster_signals(result, clusters):
    """Attach shared-wallet cluster evidence; final scoring is centralized."""
    symbol = str(result.get("symbol") or "").upper()
    row = (clusters.get("assets") or {}).get(symbol) or {}
    wallets = row.get("wallets") or []
    holding = [dict(w) for w in wallets if w.get("status") == "holding"]
    proven = [w for w in holding if w.get("proven_pre_pump_wallet")]
    for item in holding:
        item["identity"] = _wallet_identity(item.get("wallet"), item.get("chain"))
    for item in proven:
        item["identity"] = _wallet_identity(item.get("wallet"), item.get("chain"))
    result["cluster_wallet_count"] = int(row.get("wallet_count", 0) or 0)
    result["cluster_holding_wallet_count"] = len(holding)
    result["cluster_proven_holding_wallet_count"] = len(proven)
    result["cluster_holding_wallets"] = holding[:25]
    result["cluster_proven_holding_wallets"] = proven[:25]


def _merge_wallet_rows(rows):
    """Deduplicate wallet evidence across layers, preferring chain-aware IDs."""
    merged = {}
    aliases = {}
    for row in rows:
        wallet = str(row.get("wallet") or "").strip().lower()
        if not wallet:
            continue
        chain = str(row.get("chain") or "").strip().lower()
        identity = _wallet_identity(wallet, chain)
        key = aliases.get(wallet, identity)
        existing = merged.get(key)
        if existing is None:
            merged[key] = dict(row)
            aliases[wallet] = key
        else:
            existing["active"] = bool(existing.get("active")) or bool(row.get("active"))
            existing["proven"] = bool(existing.get("proven")) or bool(row.get("proven"))
            existing["shared"] = bool(existing.get("shared")) or bool(row.get("shared"))
            existing["exited"] = bool(existing.get("exited")) or bool(row.get("exited"))
            for field in ("pre_pump_first_entry_rate", "pre_pump_24h_10pct_rate"):
                values = [existing.get(field), row.get(field)]
                values = [float(v) for v in values if v is not None]
                if values:
                    existing[field] = max(values)
            existing["pre_pump_proof_attempts"] = max(
                int(existing.get("pre_pump_proof_attempts") or 0),
                int(row.get("pre_pump_proof_attempts") or 0),
            )
            existing["sources"] = sorted(set(existing.get("sources", [])) | set(row.get("sources", [])))
    return list(merged.values())


HIGH_CONVICTION_THRESHOLD = 18


def wallet_conviction_signals(result, profile_rows=None, memory=None):
    """Create one capped wallet conviction score from unique wallet evidence.

    ``profile_rows`` carries long-term signal-wallet evidence from
    ``wallet_signal_profiles.json`` and ``memory`` carries the bounded paper
    calibration memory. Both are optional: a missing or empty artifact simply
    contributes nothing. All sources are merged into one deduplicated wallet
    pool, so a wallet is never rewarded twice.
    """
    rows = []

    def add(items, source, active_default=False, proven_default=False, shared_default=False):
        for item in items or []:
            wallet = item.get("wallet")
            if not wallet:
                continue
            rows.append({
                "wallet": wallet,
                "chain": item.get("chain"),
                "active": bool(item.get("active", active_default)),
                "proven": bool(item.get("proven", proven_default)),
                "pre_pump_first_entry_rate": item.get("pre_pump_first_entry_rate"),
                "pre_pump_24h_10pct_rate": item.get("pre_pump_24h_10pct_rate"),
                "pre_pump_proof_attempts": int(item.get("pre_pump_proof_attempts") or 0),
                "shared": bool(item.get("shared", shared_default)),
                "exited": bool(item.get("exited", False)),
                "sources": [source],
            })

    for item in (result.get("radar_wallets") or []):
        add([item], "radar")
    for item in (result.get("cluster_holding_wallets") or []):
        add([dict(item, active=True, proven=bool(item.get("proven_pre_pump_wallet")), shared=True)], "cluster")
    for item in (result.get("quality_wallets") or []):
        add([dict(item, active=True, proven=bool(item.get("proven_pre_pump_wallet")))], "quality")
    for item in (profile_rows or []):
        if isinstance(item, dict):
            add([item], "profile")
    for item in ((result.get("gmgn") or {}).get("wallets") or []):
        if isinstance(item, dict):
            add([dict(item, active=True, proven=bool(item.get("proven_pre_pump_wallet") or item.get("proven")))], "gmgn")
        else:
            add([{"wallet": item, "active": True}], "gmgn")
    for item in (result.get("radar_wallets") or []):
        if item.get("state") == "exited":
            add([dict(item, active=False, exited=True)], "radar_exit")

    unique = _merge_wallet_rows(rows)
    # No matching wallet rows can mean unavailable observations, not a verified zero.
    result["wallet_evidence_available"] = bool(unique) or bool(result.get("gmgn"))
    active = [x for x in unique if x.get("active")]
    proven = [x for x in active if x.get("proven")]
    shared = [x for x in active if x.get("shared")]
    exited = [x for x in unique if x.get("exited")]
    exit_pressure = round(len(exited) / max(1, len(unique)) * 100.0, 1)
    try:
        qavg = float(result.get("quality_wallet_score_avg") or 0)
    except (TypeError, ValueError):
        qavg = 0.0

    bonus = min(10.0, 2.0 * len(active))
    bonus += min(8.0, 4.0 * len(proven))
    bonus += min(6.0, 3.0 * len(shared))
    bonus += min(4.0, qavg / 25.0)
    proof_rates = [float(x.get("pre_pump_first_entry_rate")) for x in unique if x.get("pre_pump_first_entry_rate") is not None]
    proof_rate_for_score = sum(proof_rates) / len(proof_rates) if proof_rates else 0.0
    bonus += min(5.0, proof_rate_for_score / 20.0)
    bonus -= min(5.0, exit_pressure / 20.0)

    # Long-term wallet history: bounded contribution from the descriptive
    # signal-wallet profile layer. These wallets are already deduplicated into
    # `unique` above, so this can only add depth, never a second reward.
    profile_score = profile_component(profile_rows)
    longterm_proven = [
        row for row in (profile_rows or [])
        if isinstance(row, dict)
        and row.get("long_term_proven")
        and str(row.get("profile_state") or "") not in DISTRIBUTION_STATES
    ]
    bonus += profile_score

    # Paper calibration is advisory and bounded. The signature is built from the
    # pre-calibration conviction score so the score never calibrates itself.
    base_conviction = round(max(0.0, min(30.0, bonus)), 1)
    calibration_bonus, calibration_status = lookup_calibration(
        memory,
        calibration_signature(
            bool(proven),
            bool(shared),
            base_conviction >= HIGH_CONVICTION_THRESHOLD,
        ),
    )
    bonus += calibration_bonus

    result["wallet_conviction_score"] = round(max(0.0, min(30.0, bonus)), 1)
    result["wallet_conviction_score_pre_calibration"] = base_conviction
    result["wallet_profile_score"] = profile_score
    result["wallet_profile_wallet_count"] = len(profile_rows or [])
    result["wallet_longterm_proven_count"] = len(longterm_proven)
    result["wallet_profile_wallets"] = [dict(row) for row in (profile_rows or [])][:25]
    result["wallet_calibration_bonus"] = calibration_bonus
    result["wallet_calibration_status"] = calibration_status
    result["wallet_unique_active_count"] = len(active)
    result["wallet_unique_proven_count"] = len(proven)
    result["wallet_unique_shared_count"] = len(shared)
    result["wallet_exit_pressure"] = exit_pressure
    result["wallet_signal_quality"] = round(qavg, 1)
    result["wallet_conviction_wallets"] = unique[:30]
    if bonus:
        result["score"] = round(float(result.get("score") or 0) + result["wallet_conviction_score"], 1)
    reasons = result.setdefault("reasons", [])
    if active:
        reasons.append(f"اعتماد ولت یکپارچه: {len(active)} فعال")
    proof_rates = [float(x.get("pre_pump_first_entry_rate")) for x in unique if x.get("pre_pump_first_entry_rate") is not None]
    proof_attempts = sum(int(x.get("pre_pump_proof_attempts") or 0) for x in unique)
    proof_rate = round(sum(proof_rates) / len(proof_rates), 1) if proof_rates else None
    result["wallet_pre_pump_proof_rate"] = proof_rate
    result["wallet_pre_pump_proof_attempts"] = proof_attempts
    if proven:
        reasons.append(f"ولت معتبر یکتا: {len(proven)}")
    if proof_rate is not None:
        reasons.append(f"اثبات پیش‌پامپ تاریخی: {proof_rate:.1f}%")
    if shared:
        reasons.append(f"ولت مشترک یکتا: {len(shared)}")
    if exit_pressure > 0:
        reasons.append(f"فشار خروج ولت: {exit_pressure:.1f}%")
    if longterm_proven:
        reasons.append(f"سابقه بلندمدت ولت: {len(longterm_proven)} معتبر")
    if profile_score:
        reasons.append(f"امتیاز سابقه بلندمدت: {profile_score:.1f}/12")
    if calibration_bonus:
        reasons.append(f"کالیبراسیون کاغذی: {calibration_bonus:+.1f}")





def save_history(history):
    HISTORY_FILE.write_text(json.dumps(history, indent=2))


def pct(now, old):
    if old in (None, 0):
        return None
    return (now / old - 1.0) * 100.0


def nearest(history, target, tolerance):
    best = None
    best_diff = None
    for item in history:
        ts = item.get("timestamp", 0)
        diff = abs(ts - target)
        if diff <= tolerance and (best_diff is None or diff < best_diff):
            best, best_diff = item, diff
    return best


def historical_cmc_volume_batch(coins, history, now_ts):
    missing = []
    for coin in coins:
        if not is_primary_crypto_asset(coin):
            continue
        symbol = coin.get("symbol", "")
        cmc_id = coin.get("id")
        rows = history.get(symbol, [])
        has_14d = any(abs(x.get("timestamp", 0) - (now_ts - 14 * 86400)) <= 4 * 86400 for x in rows)
        if symbol and cmc_id and not has_14d:
            missing.append((symbol, cmc_id))

    # Keep historical requests bounded. CMC supports multiple comma-separated IDs.
    missing = missing[:1000]
    for i in range(0, len(missing), 40):
        batch = missing[i:i + 40]
        ids = ",".join(str(cmc_id) for _, cmc_id in batch)
        try:
            data = cmc(
                "/v3/cryptocurrency/quotes/historical",
                {"id": ids, "count": 15, "interval": "daily", "convert": "USD", "skip_invalid": "true"},
            )
            returned = data.get("data") or {}
            for symbol, cmc_id in batch:
                item = returned.get(str(cmc_id)) or {}
                rows = history.setdefault(symbol, [])
                existing = {int(x.get("timestamp", 0)): x for x in rows}
                for q in item.get("quotes", []) or []:
                    usd = q.get("quote", {}).get("USD", {})
                    volume = usd.get("volume_24h")
                    price = usd.get("price")
                    ts_text = q.get("timestamp")
                    if volume is None or price is None or not ts_text:
                        continue
                    try:
                        ts = int(datetime.fromisoformat(ts_text.replace("Z", "+00:00")).timestamp())
                    except ValueError:
                        continue
                    existing[ts] = {"timestamp": ts, "volume": float(volume), "price": float(price), "source": "cmc_historical"}
                history[symbol] = sorted(existing.values(), key=lambda x: x.get("timestamp", 0))[-120:]
        except requests.RequestException as e:
            print(f"CMC batch history warning: {e}")
        time.sleep(0.5)



def volume_signals(symbol, volume, price, history, now_ts):
    rows = history.setdefault(symbol, [])
    rows.append({"timestamp": now_ts, "volume": volume, "price": price, "source": "snapshot"})
    cutoff = now_ts - 30 * 86400
    history[symbol] = [x for x in rows if x.get("timestamp", 0) >= cutoff]
    rows = history[symbol]

    targets = {
        "1d": (1 * 86400, 18 * 3600),
        "3d": (3 * 86400, 36 * 3600),
        "7d": (7 * 86400, 60 * 3600),
        "14d": (14 * 86400, 72 * 3600),
    }
    changes = {}
    for name, (age, tol) in targets.items():
        old = nearest(rows, now_ts - age, tol)
        changes[name] = pct(volume, old["volume"]) if old else None

    available = [v for v in changes.values() if v is not None]
    positive = [v for v in available if v > 0]
    max_positive = max(positive) if positive else 0.0

    early = any(v > 0 for v in available)
    strong = any(v >= 3 for v in available)
    acceleration = any(v >= 10 for v in available)

    return changes, early, strong, acceleration, max_positive


BINANCE_SYMBOLS = None
BINANCE_FUTURES_SYMBOLS = None
BYBIT_SPOT_SYMBOLS = None
BYBIT_LINEAR_SYMBOLS = None
GATE_FUTURES_SYMBOLS = None



def load_binance_futures_symbols():
    global BINANCE_FUTURES_SYMBOLS
    if BINANCE_FUTURES_SYMBOLS is not None:
        return BINANCE_FUTURES_SYMBOLS
    try:
        data = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/exchangeInfo", timeout=30)
        BINANCE_FUTURES_SYMBOLS = {
            x["symbol"] for x in data.get("symbols", [])
            if x.get("status") == "TRADING"
            and x.get("quoteAsset") == "USDT"
            and x.get("contractType") == "PERPETUAL"
        }
    except requests.RequestException as e:
        print(f"Binance Futures exchangeInfo warning: {e}")
        BINANCE_FUTURES_SYMBOLS = set()
    return BINANCE_FUTURES_SYMBOLS


def load_binance_symbols():
    global BINANCE_SYMBOLS
    if BINANCE_SYMBOLS is not None:
        return BINANCE_SYMBOLS
    try:
        data = get_json(BASE_BINANCE + "/api/v3/exchangeInfo", timeout=30)
        BINANCE_SYMBOLS = {
            x["symbol"]
            for x in data.get("symbols", [])
            if x.get("status") == "TRADING"
            and x.get("quoteAsset") == "USDT"
            and x.get("isSpotTradingAllowed", True)
        }
    except requests.RequestException as e:
        print(f"Binance exchangeInfo warning: {e}")
        BINANCE_SYMBOLS = set()
    return BINANCE_SYMBOLS


def binance_symbol(symbol):
    candidate = f"{str(symbol).upper()}USDT"
    return candidate if candidate in load_binance_symbols() else None


def load_bybit_symbols():
    global BYBIT_SPOT_SYMBOLS, BYBIT_LINEAR_SYMBOLS
    if BYBIT_SPOT_SYMBOLS is not None and BYBIT_LINEAR_SYMBOLS is not None:
        return BYBIT_SPOT_SYMBOLS, BYBIT_LINEAR_SYMBOLS

    def fetch(category):
        symbols = set()
        cursor = None
        for _ in range(5):
            params = {"category": category, "limit": 1000}
            if cursor:
                params["cursor"] = cursor
            try:
                data = get_json(BASE_BYBIT + "/v5/market/instruments-info", params, timeout=30)
                result = data.get("result", {})
                for item in result.get("list", []):
                    if item.get("status") == "Trading" and item.get("quoteCoin") == "USDT":
                        symbols.add(item.get("symbol"))
                cursor = result.get("nextPageCursor")
                if not cursor:
                    break
            except requests.RequestException as e:
                print(f"Bybit {category} instruments warning: {e}")
                break
        return symbols

    BYBIT_SPOT_SYMBOLS = fetch("spot")
    BYBIT_LINEAR_SYMBOLS = fetch("linear")
    return BYBIT_SPOT_SYMBOLS, BYBIT_LINEAR_SYMBOLS


def binance_symbol(symbol):
    candidate = f"{str(symbol).upper()}USDT"
    return candidate if candidate in load_binance_symbols() else None



def gate_contract(symbol):
    return f"{str(symbol).upper()}_USDT"


def load_gate_futures_symbols():
    global GATE_FUTURES_SYMBOLS
    if GATE_FUTURES_SYMBOLS is not None:
        return GATE_FUTURES_SYMBOLS
    symbols = set()
    try:
        data = get_json(BASE_GATE + "/api/v4/futures/usdt/contracts", timeout=30)
        for item in data if isinstance(data, list) else []:
            name = item.get("name")
            state = str(item.get("status") or item.get("state") or "normal").lower()
            if name and state in ("normal", "trading") and name.endswith("_USDT"):
                # Normalize Gate's BTC_USDT form to the scanner's BTCUSDT form.
                symbols.add(name.replace("_", ""))
    except requests.RequestException as e:
        print(f"Gate Futures contracts warning: {e}")
    GATE_FUTURES_SYMBOLS = symbols
    print(f"Gate Futures contract coverage: {len(symbols)} USDT perpetual contracts")
    return GATE_FUTURES_SYMBOLS


def futures_symbol_info(symbol):
    candidate = f"{str(symbol).upper()}USDT"
    exchanges = []
    if candidate in load_binance_futures_symbols():
        exchanges.append("Binance Futures")
    _, linear = load_bybit_symbols()
    if candidate in linear:
        exchanges.append("Bybit Futures")
    if candidate in load_gate_futures_symbols():
        exchanges.append("Gate Futures")
    return candidate if exchanges else None, exchanges


def bybit_symbol(symbol):
    candidate = f"{str(symbol).upper()}USDT"
    spot, linear = load_bybit_symbols()
    # Futures stop monitoring must prefer the linear contract when the
    # same symbol is also listed on spot. Spot candles cannot safely monitor
    # a USDT perpetual position.
    if candidate in linear:
        return candidate, "linear"
    if candidate in spot:
        return candidate, "spot"
    return None, None


def candles(symbol, interval, limit=220):
    pair = f"{str(symbol).upper()}USDT"
    if pair in load_binance_futures_symbols():
        try:
            data = get_json(
                BASE_BINANCE_FUTURES + "/fapi/v1/klines",
                {"symbol": pair, "interval": interval, "limit": limit},
                timeout=15,
            )
            if isinstance(data, list) and len(data) >= 60:
                return data
        except requests.RequestException:
            pass

    pair, category = bybit_symbol(symbol)
    if pair and category == "linear":
        bybit_interval = {"5m": "5", "15m": "15", "1h": "60", "4h": "240", "1d": "D"}.get(interval)
        if bybit_interval:
            try:
                data = get_json(
                    BASE_BYBIT + "/v5/market/kline",
                    {"category": category, "symbol": pair, "interval": bybit_interval, "limit": min(limit, 1000)},
                    timeout=15,
                )
                rows = (data.get("result") or {}).get("list") or []
                if len(rows) >= 60:
                    rows = list(reversed(rows))
                    return [[r[0], r[1], r[2], r[3], r[4], r[5]] for r in rows]
            except requests.RequestException:
                pass

    gate_pair = pair
    if gate_pair in load_gate_futures_symbols():
        gate_pair = gate_contract(symbol)
        gate_interval = {"5m": "5m", "15m": "15m", "1h": "1h", "4h": "4h", "1d": "1d"}.get(interval)
        if gate_interval:
            try:
                data = get_json(
                    BASE_GATE + "/api/v4/futures/usdt/candlesticks",
                    {"contract": gate_pair, "interval": gate_interval, "limit": min(limit, 2000)},
                    timeout=15,
                )
                rows = data if isinstance(data, list) else []
                if len(rows) >= 60:
                    rows = sorted(rows, key=lambda r: r.get("t", 0))
                    return [
                        [int(r.get("t", 0)) * 1000, r.get("o"), r.get("h"), r.get("l"), r.get("c"), r.get("sum", 0)]
                        for r in rows
                    ]
            except requests.RequestException:
                pass
    return []


def fetch_position_ticker(symbol, source):
    """Fetch a fresh mark from the exact venue that owns an open position."""
    pair = f"{str(symbol).upper()}USDT"
    try:
        if source == "Binance Futures":
            if pair not in load_binance_futures_symbols():
                return None
            data = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/ticker/price", {"symbol": pair}, timeout=15)
            price = float(data.get("price") or 0) if isinstance(data, dict) else 0.0
        elif source == "Bybit Futures":
            bybit_pair, category = bybit_symbol(symbol)
            if not bybit_pair or category != "linear":
                return None
            data = get_json(
                BASE_BYBIT + "/v5/market/tickers",
                {"category": "linear", "symbol": bybit_pair},
                timeout=15,
            )
            rows = (data.get("result") or {}).get("list") if isinstance(data, dict) else None
            price = float(rows[0].get("lastPrice") or 0) if isinstance(rows, list) and rows else 0.0
        elif source == "Gate Futures":
            if pair not in load_gate_futures_symbols():
                return None
            data = get_json(
                BASE_GATE + "/api/v4/futures/usdt/tickers",
                {"contract": gate_contract(symbol)},
                timeout=15,
            )
            rows = data if isinstance(data, list) else []
            expected = gate_contract(symbol)
            match = next((row for row in rows if isinstance(row, dict) and row.get("contract") == expected), None)
            price = float(match.get("last") or 0) if match else 0.0
        else:
            return None
        observed_at = datetime.now(timezone.utc).isoformat()
        if not math.isfinite(price) or price <= 0:
            return None
        return {"price": price, "source": source, "observed_at": observed_at}
    except (requests.RequestException, TypeError, ValueError, KeyError, IndexError, OverflowError) as exc:
        print(f"Paper position ticker warning for {symbol} on {source}: {exc}")
        return None


def build_paper_position_price_map(ftickers, open_positions):
    """Use entry-venue marks for held positions; never substitute another venue."""
    prices = {
        pair[:-4]: {
            "price": ticker.get("price"),
            "source": ticker.get("source"),
            "observed_at": ticker.get("observed_at"),
        }
        for pair, ticker in (ftickers or {}).items()
        if pair.endswith("USDT")
    }
    for position in open_positions or []:
        symbol = str(position.get("symbol") or "").upper()
        source = str(position.get("source") or "")
        if not symbol:
            continue
        # A selected-volume venue is not an acceptable fallback for an open
        # position. If its entry venue cannot be queried, omit the mark so the
        # simulator fails closed and blocks entries.
        prices.pop(symbol, None)
        quote = fetch_position_ticker(symbol, source)
        if quote is not None:
            prices[symbol] = quote
    return prices


def fetch_stop_candles(symbol, source, start_time_ms=None):
    """Fetch the next contiguous one-minute OHLC batch from the position's venue.

    The caller persists the last checked candle. Supplying that cursor as the
    API start bound lets long outages recover in bounded batches instead of
    repeatedly fetching only the newest 1,000 minutes.
    """
    pair = f"{str(symbol).upper()}USDT"
    try:
        start_ms = max(0, int(start_time_ms or 0))
        if source == "Binance Futures":
            if pair not in load_binance_futures_symbols():
                return None
            params = {"symbol": pair, "interval": "1m", "limit": 1000}
            if start_ms:
                params["startTime"] = start_ms
            rows = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/klines", params, timeout=15)
            if not isinstance(rows, list):
                return None
            return [[int(r[0]), r[1], r[2], r[3], r[4]] for r in rows if isinstance(r, list) and len(r) >= 5]
        if source == "Bybit Futures":
            bybit_pair, category = bybit_symbol(symbol)
            if not bybit_pair or category != "linear":
                return None
            params = {"category": "linear", "symbol": bybit_pair, "interval": "1", "limit": 1000}
            if start_ms:
                # Bybit returns the newest rows first. Bound each request to a
                # forward window so reversing the response always starts at the
                # persisted cursor, even after outages longer than 1,000 minutes.
                now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                latest_closed_ms = (now_ms // 60000 - 1) * 60000
                end_ms = min(start_ms + 999 * 60000, latest_closed_ms)
                if end_ms < start_ms:
                    return []
                params["start"] = start_ms
                params["end"] = end_ms
            data = get_json(BASE_BYBIT + "/v5/market/kline", params, timeout=15)
            rows = (data.get("result") or {}).get("list") if isinstance(data, dict) else None
            if not isinstance(rows, list):
                return None
            return [[int(r[0]), r[1], r[2], r[3], r[4]] for r in reversed(rows) if isinstance(r, list) and len(r) >= 5]
        if source == "Gate Futures":
            if pair not in load_gate_futures_symbols():
                return None
            params = {"contract": gate_contract(symbol), "interval": "1m"}
            if start_ms:
                # Gate rejects limit together with from/to. Use a bounded
                # time-range page instead; the next poll resumes from the
                # persisted cursor and advances through another contiguous batch.
                params["from"] = start_ms // 1000
                params["to"] = int(datetime.now(timezone.utc).timestamp()) - 60
            else:
                params["limit"] = 1000
            rows = get_json(BASE_GATE + "/api/v4/futures/usdt/candlesticks", params, timeout=15)
            if not isinstance(rows, list):
                return None
            return [[int(r.get("t", 0)) * 1000, r.get("o"), r.get("h"), r.get("l"), r.get("c")]
                    for r in rows if isinstance(r, dict)]
    except (requests.RequestException, TypeError, ValueError, KeyError, IndexError) as exc:
        print(f"Paper stop-candle warning for {symbol} on {source}: {exc}")
        return None
    return None





FUTURES_HISTORY_FILE = Path("futures_volume_history.json")
FUTURES_DERIVATIVES_HISTORY_FILE = Path("futures_derivatives_history.json")


def futures_tickers():
    out = {}
    sources = {}
    exchange_sources = {}

    try:
        data = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/ticker/24hr", timeout=30)
        binance_ticker_observed_at = datetime.now(timezone.utc).isoformat()
        for x in data if isinstance(data, list) else []:
            symbol = x.get("symbol")
            if symbol and symbol.endswith("USDT"):
                out[symbol] = {
                    "volume": float(x.get("quoteVolume") or 0),
                    "price": float(x.get("lastPrice") or 0),
                    "change24": float(x.get("priceChangePercent") or 0),
                    "source": "Binance Futures",
                    "observed_at": binance_ticker_observed_at,
                }
                sources[symbol] = "Binance Futures"
                exchange_sources.setdefault(symbol, set()).add("Binance Futures")
    except requests.RequestException as e:
        print(f"Binance Futures ticker warning: {e}")

    # Bulk public endpoint: funding rates for all currently listed contracts.
    try:
        premium_rows = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/premiumIndex", timeout=30)
        for item in premium_rows if isinstance(premium_rows, list) else []:
            pair = item.get("symbol")
            if pair and pair in out:
                try:
                    out[pair]["binance_funding_rate"] = float(item.get("lastFundingRate"))
                except (TypeError, ValueError):
                    pass
    except requests.RequestException as e:
        print(f"Binance Futures funding warning: {e}")

    try:
        data = get_json(BASE_BYBIT + "/v5/market/tickers", {"category": "linear"}, timeout=30)
        bybit_ticker_observed_at = datetime.now(timezone.utc).isoformat()
        for x in ((data.get("result") or {}).get("list") or []):
            symbol = x.get("symbol")
            if not symbol or not symbol.endswith("USDT"):
                continue
            volume = float(x.get("turnover24h") or 0)
            price = float(x.get("lastPrice") or 0)
            if volume <= 0 or price <= 0:
                continue
            exchange_sources.setdefault(symbol, set()).add("Bybit Futures")
            if symbol not in out or volume > out[symbol]["volume"]:
                out[symbol] = {
                    "volume": volume,
                    "price": price,
                    "change24": float(x.get("price24hPcnt") or 0) * 100,
                    "source": "Bybit Futures",
                    "observed_at": bybit_ticker_observed_at,
                }
                sources[symbol] = "Bybit Futures"
            try:
                oi_value = float(x.get("openInterestValue") or 0)
                if oi_value > 0:
                    out[symbol]["bybit_open_interest_usd"] = oi_value
            except (TypeError, ValueError):
                pass
            try:
                out[symbol]["bybit_funding_rate"] = float(x.get("fundingRate"))
            except (TypeError, ValueError):
                pass
    except requests.RequestException as e:
        print(f"Bybit Futures ticker warning: {e}")

    # Emergency public fallback for GitHub-hosted runners when Binance/Bybit
    # are blocked by regional/IP restrictions. Gate's public Futures API is
    # unauthenticated and provides USDT perpetual tickers.
    try:
        data = get_json(BASE_GATE + "/api/v4/futures/usdt/tickers", timeout=30)
        gate_ticker_observed_at = datetime.now(timezone.utc).isoformat()
        for x in data if isinstance(data, list) else []:
            raw_symbol = x.get("contract")
            symbol = raw_symbol.replace("_", "") if raw_symbol else None
            if not symbol or not symbol.endswith("USDT"):
                continue
            volume = float(x.get("volume_24h_quote") or x.get("volume_24h_usd") or x.get("volume_24h") or 0)
            price = float(x.get("last") or 0)
            if volume <= 0 or price <= 0:
                continue
            exchange_sources.setdefault(symbol, set()).add("Gate Futures")
            if symbol not in out or volume > out[symbol]["volume"]:
                out[symbol] = {
                    "volume": volume,
                    "price": price,
                    "change24": float(x.get("change_percentage") or 0),
                    "source": "Gate Futures",
                    "observed_at": gate_ticker_observed_at,
                }
                sources[symbol] = "Gate Futures"
            try:
                out[symbol]["gate_funding_rate"] = float(x.get("funding_rate"))
            except (TypeError, ValueError):
                pass
    except requests.RequestException as e:
        print(f"Gate Futures ticker warning: {e}")

    for pair, item in out.items():
        item["exchange_sources"] = sorted(exchange_sources.get(pair, set()))
        # Preserve the timestamp captured immediately after the selected venue's
        # ticker response; do not make a slow later request refresh stale quotes.
        item.setdefault("observed_at", None)
    print(f"Futures ticker coverage: {len(out)} contracts; sources={sorted(set(sources.values()))}")
    return out


def load_futures_derivatives_history():
    if not FUTURES_DERIVATIVES_HISTORY_FILE.exists():
        return {}
    try:
        data = json.loads(FUTURES_DERIVATIVES_HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception as e:
        raise RuntimeError(
            f"Futures derivatives history is unreadable; refusing to overwrite it: {e}"
        ) from e
    if not isinstance(data, dict):
        raise RuntimeError("Futures derivatives history has an invalid root; refusing to overwrite it.")
    if any(not isinstance(rows, list) for rows in data.values()):
        raise RuntimeError("Futures derivatives history has an invalid symbol series; refusing to overwrite it.")
    if any(not isinstance(item, dict) for rows in data.values() for item in rows):
        raise RuntimeError("Futures derivatives history contains an invalid observation; refusing to overwrite it.")
    return data


def save_futures_derivatives_history(history):
    temp_path = FUTURES_DERIVATIVES_HISTORY_FILE.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(history, indent=2), encoding="utf-8")
    temp_path.replace(FUTURES_DERIVATIVES_HISTORY_FILE)


def enrich_futures_derivatives(results, tickers):
    """Attach observed derivatives metrics; missing values stay missing."""
    history = load_futures_derivatives_history()
    now = int(datetime.now(timezone.utc).timestamp())
    binance_symbols = load_binance_futures_symbols()
    selected = {
        str(row.get("futures_contract") or "")
        for row in sorted(results, key=lambda x: float(x.get("current_volume") or 0), reverse=True)[:50]
    }
    for row in results:
        pair = str(row.get("futures_contract") or "")
        ticker = tickers.get(pair) or {}
        exchanges = ticker.get("exchange_sources") or []
        oi_usd = None
        oi_source = None
        taker_ratio = None
        funding = ticker.get("binance_funding_rate")
        funding_source = "Binance Futures" if funding is not None else None

        if pair in selected and pair in binance_symbols:
            try:
                oi = get_json(BASE_BINANCE_FUTURES + "/fapi/v1/openInterest", {"symbol": pair}, timeout=12)
                units = float(oi.get("openInterest") or 0)
                mark = float(ticker.get("price") or row.get("price_usd") or 0)
                if units > 0 and mark > 0:
                    oi_usd = units * mark
                    oi_source = "Binance Futures"
            except (requests.RequestException, TypeError, ValueError) as e:
                print(f"Binance OI warning for {pair}: {e}")
            try:
                taker_rows = get_json(
                    BASE_BINANCE_FUTURES + "/futures/data/takerlongshortRatio",
                    {"symbol": pair, "period": "5m", "limit": 1}, timeout=12,
                )
                if isinstance(taker_rows, list) and taker_rows:
                    taker_ratio = float(taker_rows[-1].get("buySellRatio"))
            except (requests.RequestException, TypeError, ValueError) as e:
                print(f"Binance taker-flow warning for {pair}: {e}")

        if oi_usd is None and ticker.get("bybit_open_interest_usd") is not None:
            try:
                oi_usd = float(ticker.get("bybit_open_interest_usd"))
                oi_source = "Bybit Futures"
            except (TypeError, ValueError):
                pass
        if funding is None and ticker.get("bybit_funding_rate") is not None:
            funding = ticker.get("bybit_funding_rate")
            funding_source = "Bybit Futures"
        if funding is None and ticker.get("gate_funding_rate") is not None:
            funding = ticker.get("gate_funding_rate")
            funding_source = "Gate Futures"

        rows = history.setdefault(pair, [])
        previous = next((item for item in reversed(rows)
            if oi_usd is not None and item.get("open_interest_source") == oi_source
            and item.get("open_interest_usd") is not None
            and 0 < now - int(item.get("timestamp") or 0) <= 48 * 3600), None)
        oi_change = None
        if previous:
            old_oi = float(previous.get("open_interest_usd") or 0)
            if old_oi > 0:
                oi_change = (oi_usd / old_oi - 1.0) * 100.0

        snapshot = {
            "timestamp": now,
            "open_interest_usd": round(oi_usd, 4) if oi_usd is not None else None,
            "open_interest_source": oi_source,
            "funding_rate": funding,
            "funding_source": funding_source,
            "taker_buy_sell_ratio": taker_ratio,
        }
        if oi_usd is not None or funding is not None or taker_ratio is not None:
            if not rows or rows[-1].get("timestamp") != now:
                rows.append(snapshot)
            history[pair] = [item for item in rows if now - int(item.get("timestamp") or 0) <= 30 * 86400][-500:]

        row["futures_derivatives"] = {
            "open_interest_change_pct": round(oi_change, 3) if oi_change is not None else None,
            "open_interest_usd": round(oi_usd, 4) if oi_usd is not None else None,
            "funding_rate": funding,
            "taker_buy_sell_ratio": taker_ratio,
            "exchange_count": len(set(exchanges)),
            "source": {"open_interest": oi_source, "funding": funding_source,
                       "taker_flow": "Binance Futures" if taker_ratio is not None else None},
            "observed_at": now,
        }
    save_futures_derivatives_history(history)


def load_futures_history():
    if not FUTURES_HISTORY_FILE.exists():
        return {}
    try:
        return json.loads(FUTURES_HISTORY_FILE.read_text())
    except Exception:
        return {}


def save_futures_history(history):
    FUTURES_HISTORY_FILE.write_text(json.dumps(history, indent=2))


def futures_daily_backfill(symbols, history, preferred_sources=None):
    """Refresh daily futures volume using the SAME exchange as the live ticker."""
    now = int(datetime.now(timezone.utc).timestamp())
    stale_before = now - 36 * 3600
    fetched = 0
    preferred_sources = preferred_sources or {}
    binance_futures = load_binance_futures_symbols()
    _, bybit_linear = load_bybit_symbols()
    gate_futures = load_gate_futures_symbols()

    source_specs = {
        "Binance Futures": ("binance_futures", binance_futures),
        "Bybit Futures": ("bybit_futures", bybit_linear),
        "Gate Futures": ("gate_futures", gate_futures),
    }

    for pair in symbols:
        wanted = preferred_sources.get(pair)
        sources_to_try = []
        if wanted in source_specs:
            sources_to_try.append(wanted)
        sources_to_try.extend(name for name in source_specs if name != wanted)

        got = False
        for source_name in sources_to_try:
            source_key, supported = source_specs[source_name]
            if pair not in supported:
                continue

            rows = [x for x in history.get(pair, []) if x.get("source") == source_key]
            fresh = (
                rows
                and max(int(x.get("timestamp", 0)) for x in rows) >= stale_before
                and all(float(x.get("price") or 0) > 0 for x in rows)
            )
            if fresh:
                got = True
                break

            try:
                new_rows = []
                if source_key == "binance_futures":
                    data = get_json(
                        BASE_BINANCE_FUTURES + "/fapi/v1/klines",
                        {"symbol": pair, "interval": "1d", "limit": 16},
                        timeout=15,
                    )
                    if isinstance(data, list) and data:
                        new_rows = [
                            {"timestamp": int(x[0]) // 1000, "volume": float(x[7]),
                             "price": float(x[4]), "source": source_key}
                            for x in data if float(x[7] or 0) > 0
                        ]

                elif source_key == "bybit_futures":
                    data = get_json(
                        BASE_BYBIT + "/v5/market/kline",
                        {"category": "linear", "symbol": pair, "interval": "D", "limit": 16},
                        timeout=15,
                    )
                    rows2 = ((data.get("result") or {}).get("list") or [])
                    new_rows = [
                        {"timestamp": int(x[0]) // 1000, "volume": float(x[6]),
                         "price": float(x[4]), "source": source_key}
                        for x in rows2 if float(x[6] or 0) > 0
                    ]

                else:
                    data = get_json(
                        BASE_GATE + "/api/v4/futures/usdt/candlesticks",
                        {"contract": gate_contract(pair[:-4]), "interval": "1d", "limit": 16},
                        timeout=15,
                    )
                    rows3 = data if isinstance(data, list) else []
                    new_rows = [
                        {"timestamp": int(x.get("t", 0)),
                         "volume": float(x.get("sum_quote") or x.get("volume_quote") or x.get("sum") or 0),
                         "price": float(x.get("c") or x.get("close") or 0),
                         "source": source_key}
                        for x in rows3
                        if float(x.get("sum_quote") or x.get("volume_quote") or x.get("sum") or 0) > 0
                    ]

                if new_rows:
                    history[pair] = [
                        x for x in history.get(pair, []) if x.get("source") != source_key
                    ] + new_rows
                    history[pair] = sorted(
                        history[pair],
                        key=lambda x: int(x.get("timestamp", 0))
                    )[-60:]
                    got = True
                    break
            except requests.RequestException:
                continue

        if got:
            fetched += 1
        time.sleep(0.025)

    print(f"Futures daily history refreshed/matched: {fetched}/{len(symbols)}")
    return history


def futures_volume_signals(pair, current_volume, history, current_source=None):
    """Compare live and historical volume on the SAME futures venue."""
    source_map = {
        "Binance Futures": "binance_futures",
        "Bybit Futures": "bybit_futures",
        "Gate Futures": "gate_futures",
    }
    wanted = source_map.get(current_source)
    rows = history.get(pair, [])
    if wanted:
        rows = [x for x in rows if x.get("source") == wanted]
    rows = sorted(rows, key=lambda x: x.get("timestamp", 0))
    if not rows:
        return {"1d": None, "2d": None, "3d": None, "7d": None, "14d": None}
    now = int(datetime.now(timezone.utc).timestamp())
    out = {}
    for name, days in (("1d", 1), ("2d", 2), ("3d", 3), ("7d", 7), ("14d", 14)):
        old = nearest(rows, now - days * 86400, 36 * 3600 if days <= 3 else 72 * 3600)
        out[name] = pct(current_volume, old.get("volume")) if old else None
    return out


def futures_price_change(pair, current_price, history, current_source=None, days=7):
    """Return a forward-safe price change using the selected perpetual venue."""
    source_map = {
        "Binance Futures": "binance_futures",
        "Bybit Futures": "bybit_futures",
        "Gate Futures": "gate_futures",
    }
    wanted = source_map.get(current_source)
    rows = history.get(pair, [])
    if wanted:
        rows = [x for x in rows if x.get("source") == wanted]
    rows = sorted(rows, key=lambda x: x.get("timestamp", 0))
    if not rows or not current_price or current_price <= 0:
        return None
    now = int(datetime.now(timezone.utc).timestamp())
    old = nearest(rows, now - days * 86400, 72 * 3600)
    old_price = float(old.get("price") or 0) if old else 0
    return pct(float(current_price), old_price) if old_price > 0 else None

def ema(values, period):
    if len(values) < period:
        return None
    k = 2 / (period + 1)
    value = sum(values[:period]) / period
    for x in values[period:]:
        value = x * k + value * (1 - k)
    return value


def rsi(closes, period=14):
    if len(closes) <= period:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        d = closes[i] - closes[i - 1]
        gains.append(max(d, 0))
        losses.append(max(-d, 0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
    if avg_loss == 0:
        return 100.0
    return 100 - (100 / (1 + avg_gain / avg_loss))


def technical_for_interval(symbol, interval):
    data = candles(symbol, interval)
    if not data:
        return {}

    closes = [float(x[4]) for x in data]
    highs = [float(x[2]) for x in data]
    lows = [float(x[3]) for x in data]
    vols = [float(x[5]) for x in data]

    e5, e13, e20 = ema(closes, 5), ema(closes, 13), ema(closes, 20)
    e50, e200 = ema(closes, 50), ema(closes, 200)
    r = rsi(closes)

    macd_fast = ema(closes, 12)
    macd_slow = ema(closes, 26)
    macd = (macd_fast - macd_slow) if macd_fast is not None and macd_slow is not None else None

    typical = [(h + l + c) / 3 for h, l, c in zip(highs, lows, closes)]
    vwap_window = min(50, len(typical))
    vol_sum = sum(vols[-vwap_window:])
    vwap = (
        sum(typical[-vwap_window + i] * vols[-vwap_window + i] for i in range(vwap_window)) / vol_sum
        if vol_sum > 0 else None
    )

    volume_ratio = (
        vols[-1] / (sum(vols[-21:-1]) / min(20, len(vols) - 1))
        if len(vols) >= 22 and sum(vols[-21:-1]) > 0 else None
    )

    # Ichimoku (standard 9/26/52 settings). We keep the raw levels so the
    # scanner can distinguish developing bullish structure from late extension.
    ichimoku_tenkan = None
    ichimoku_kijun = None
    ichimoku_span_a = None
    ichimoku_span_b = None
    if len(closes) >= 52:
        tenkan_high = max(highs[-9:])
        tenkan_low = min(lows[-9:])
        kijun_high = max(highs[-26:])
        kijun_low = min(lows[-26:])
        ichimoku_tenkan = (tenkan_high + tenkan_low) / 2
        ichimoku_kijun = (kijun_high + kijun_low) / 2
        span_b_high = max(highs[-52:])
        span_b_low = min(lows[-52:])
        ichimoku_span_b = (span_b_high + span_b_low) / 2
        ichimoku_span_a = (ichimoku_tenkan + ichimoku_kijun) / 2

    # MACD line and signal line; a bullish cross is more useful than simply
    # checking whether MACD is positive.
    macd_signal = None
    macd_prev = None
    macd_signal_prev = None
    if len(closes) >= 35:
        macd_series = []
        for i in range(26, len(closes) + 1):
            fast = ema(closes[:i], 12)
            slow = ema(closes[:i], 26)
            if fast is not None and slow is not None:
                macd_series.append(fast - slow)
        if macd_series:
            macd = macd_series[-1]
            macd_signal = ema(macd_series, 9)
            if len(macd_series) >= 2:
                macd_prev = macd_series[-2]
                macd_signal_prev = ema(macd_series[:-1], 9)

    return {
        "rsi": r,
        "ema5": e5,
        "ema13": e13,
        "ema20": e20,
        "ema50": e50,
        "ema200": e200,
        "macd": macd,
        "macd_signal": macd_signal,
        "macd_bull_cross": (
            macd is not None and macd_signal is not None and
            macd_prev is not None and macd_signal_prev is not None and
            macd > macd_signal and macd_prev <= macd_signal_prev
        ),
        "vwap": vwap,
        "volume_ratio": volume_ratio,
        "ichimoku_tenkan": ichimoku_tenkan,
        "ichimoku_kijun": ichimoku_kijun,
        "ichimoku_span_a": ichimoku_span_a,
        "ichimoku_span_b": ichimoku_span_b,
        "close": closes[-1],
    }


def technical_signals(symbol):
    result = {}
    for interval in ("5m", "15m", "1h", "4h", "1d"):
        result[interval] = technical_for_interval(symbol, interval)
        time.sleep(0.03)
    return result


def score_coin(coin, volume_info, tech):
    quote = coin["quote"]["USD"]
    ch1 = float(quote.get("percent_change_1h") or 0)
    ch24 = float(quote.get("percent_change_24h") or 0)
    raw_ch7 = quote.get("percent_change_7d")
    ch7 = float(raw_ch7) if raw_ch7 is not None else None
    raw_ch30 = quote.get("percent_change_30d")
    ch30 = float(raw_ch30) if raw_ch30 is not None else None
    market_cap = float(quote.get("market_cap") or 0)
    volume = float(quote.get("volume_24h") or 0)

    changes, early, strong, acceleration, max_vol = volume_info
    current_1d = changes.get("1d")
    current_2d = changes.get("2d")
    current_3d = changes.get("3d")
    context_7d = changes.get("7d")
    context_14d = changes.get("14d")
    score = 0.0
    reasons = []

    # Short-term volume priority: 1d and 2d capture fresh 24–48h inflow.
    # 3d is context only and is never a hard exclusion by itself.
    current_positive = [v for v in (current_1d, current_2d) if v is not None and v > 0]
    current_max = max(current_positive) if current_positive else 0.0

    if current_positive:
        score += 8
        reasons.append("early volume")
    if current_max >= 25:
        score += 16
        reasons.append("strong current volume expansion")
    elif current_max >= 10:
        score += 12
        reasons.append("current volume acceleration")
    elif current_max >= 5:
        score += 9
        reasons.append("current volume +5%")
    elif current_max >= 3:
        score += 7
        reasons.append("current volume +3%")
    elif current_max >= 2:
        score += 5
        reasons.append("current volume +2%")

    if context_7d is not None and context_7d > 0:
        score += 2
        reasons.append("7d volume context")
    if context_14d is not None and context_14d > 0:
        score += 2
        reasons.append("14d volume context")

    vol_mcap = (volume / market_cap) if volume > 0 and market_cap > 0 else 0
    if vol_mcap >= 0.10:
        score += 5
        reasons.append("high vol/mcap")
    elif vol_mcap >= 0.05:
        score += 3
        reasons.append("elevated vol/mcap")

    if -2 <= ch24 <= 3:
        score += 10
        reasons.append("price very early")
    elif 3 < ch24 <= 6:
        score += 6
        reasons.append("price still early")
    elif ch24 > 15:
        score -= 10
        reasons.append("late 24h move")
    elif ch24 > 8:
        score -= 4
        reasons.append("price already moving")

    if ch7 is not None and ch7 <= 12:
        score += 3
    if ch30 is not None and ch30 <= 30:
        score += 2
    if ch1 > 0:
        score += 2

    for tf, weight in (("5m", 10), ("15m", 9), ("1h", 12), ("4h", 5), ("1d", 4)):
        t = tech.get(tf, {})
        if not t:
            continue
        r = t.get("rsi")
        if r is not None and 45 <= r <= 65:
            score += weight * 0.30
            reasons.append(f"{tf} RSI developing")
        if t.get("ema5") and t.get("ema13") and t["ema5"] > t["ema13"]:
            score += weight * 0.18
        if t.get("ema20") and t.get("ema50") and t["ema20"] > t["ema50"]:
            score += weight * 0.15
        if t.get("ema50") and t.get("ema200") and t["ema50"] > t["ema200"]:
            score += weight * 0.10
        if t.get("vwap") and t.get("close") and t["close"] >= t["vwap"]:
            score += weight * 0.17
        if t.get("volume_ratio") and t["volume_ratio"] >= 1.20:
            score += weight * 0.25
            reasons.append(f"{tf} volume confirmation")
        if t.get("macd_bull_cross"):
            score += weight * 0.35
            reasons.append(f"{tf} MACD bullish cross")
        elif t.get("macd") is not None and t.get("macd_signal") is not None and t["macd"] > t["macd_signal"]:
            score += weight * 0.12
        tenkan = t.get("ichimoku_tenkan")
        kijun = t.get("ichimoku_kijun")
        close = t.get("close")
        span_a = t.get("ichimoku_span_a")
        span_b = t.get("ichimoku_span_b")
        if tenkan is not None and kijun is not None and tenkan > kijun:
            score += weight * 0.18
            reasons.append(f"{tf} Ichimoku TK bullish")
        if close is not None and span_a is not None and span_b is not None:
            cloud_top = max(span_a, span_b)
            if close >= cloud_top:
                score += weight * 0.12

    if current_max >= 10 and ch24 <= 6:
        stage = "ACCUMULATION"
    elif current_max >= 2 and ch24 <= 3:
        stage = "EARLY"
    elif ch24 > 15:
        stage = "LATE"
    else:
        stage = "WATCH"

    return round(score, 1), reasons, stage


SOLSCAN_API_KEY = os.environ.get("SOLSCAN_API_KEY", "")
GOLDRUSH_API_KEY = os.environ.get("GOLDRUSH_API_KEY", "")
GOLDRUSH_BASE = "https://api.covalenthq.com/v1"
SOLSCAN_BASE = "https://pro-api.solscan.io/v2.0"
WALLET_HISTORY_FILE = Path("wallet_history.json")


def solscan_get(endpoint, params=None):
    if not SOLSCAN_API_KEY:
        return None
    try:
        r = session.get(
            SOLSCAN_BASE + endpoint,
            params=params or {},
            headers={"token": SOLSCAN_API_KEY, "accept": "application/json"},
            timeout=30,
        )
        r.raise_for_status()
        data = r.json()
        return data.get("data")
    except requests.RequestException as e:
        print(f"Solscan warning: {e}")
        return None


def solana_token_for_symbol(symbol):
    data = solscan_get(
        "/token/search",
        {
            "keyword": symbol,
            "search_mode": "exact",
            "search_by": "symbol",
            "exclude_unverified_token": "true",
            "sort_by": "market_cap",
            "sort_order": "desc",
            "page": 1,
            "page_size": 10,
        },
    )
    if isinstance(data, dict):
        items = data.get("items", [])
    else:
        items = data or []
    return items[0] if items else None


def solscan_wallet_layer(symbol):
    token = solana_token_for_symbol(symbol)
    if not token:
        return {}

    mint = token.get("address")
    if not mint:
        return {}

    holders_data = solscan_get(
        "/token/holders",
        {"address": mint, "page": 1, "page_size": 20},
    ) or {}
    items = holders_data.get("items", []) if isinstance(holders_data, dict) else []

    hist = solscan_get("/token/historical-data", {"address": mint, "range": 30}) or []
    hist_rows = hist.get("data", []) if isinstance(hist, dict) else hist
    hist_rows = hist_rows or []
    recent = hist_rows[-7:] if len(hist_rows) >= 7 else hist_rows

    buy7 = sum(float(x.get("total_volume_buying") or 0) for x in recent)
    sell7 = sum(float(x.get("total_volume_selling") or 0) for x in recent)
    buyers7 = sum(int(x.get("num_buyers") or 0) for x in recent)
    sellers7 = sum(int(x.get("num_sellers") or 0) for x in recent)

    top20_pct = sum(float(x.get("percentage") or 0) for x in items[:20])
    top5_pct = sum(float(x.get("percentage") or 0) for x in items[:5])

    wallet_rows = []
    for h in items:
        owner = h.get("owner")
        if owner:
            wallet_rows.append({
                "wallet": owner,
                "symbol": symbol,
                "mint": mint,
                "rank": h.get("rank"),
                "percentage": h.get("percentage"),
                "value": h.get("value"),
                "timestamp": int(datetime.now(timezone.utc).timestamp()),
            })

    return {
        "chain": "solana",
        "mint": mint,
        "symbol": symbol,
        "top5_holder_pct": top5_pct,
        "top20_holder_pct": top20_pct,
        "holders": wallet_rows,
        "buy_volume_7d": buy7,
        "sell_volume_7d": sell7,
        "buyers_7d": buyers7,
        "sellers_7d": sellers7,
        "buy_sell_ratio_7d": (buy7 / sell7) if sell7 > 0 else None,
        # Provenance only. Solscan's flow is all-participant token flow and is
        # never replaced by GMGN smart-money flow for the same asset.
        "flow_provider": FLOW_PROVIDER_SOLSCAN,
        "flow_semantics": FLOW_SEMANTICS_TOKEN_FLOW,
    }


GOLDRUSH_TRANSIENT_STATUS = (429, 500, 502, 503, 504)

GOLDRUSH_OUTCOME_EMPTY = "empty"
GOLDRUSH_OUTCOME_OK = "ok"
GOLDRUSH_OUTCOME_UNUSABLE = "unusable"
GOLDRUSH_OUTCOME_UNKNOWN_TOKEN = "unknown_token"
GOLDRUSH_OUTCOME_UNAVAILABLE = "unavailable"
GOLDRUSH_OUTCOME_NOT_CONFIGURED = "not_configured"

# Why each request failed, keyed by request path. Coverage reporting needs this:
# a request that never delivered is not the same as a provider that answered
# with no holders, and reporting one as the other turns a run fault into a
# permanent statement about the asset.
_GOLDRUSH_OUTCOMES = {}


def _holders_path(chain, address):
    return f"/{chain}/tokens/{address}/token_holders_v2/"


# Infrastructure that cannot be a discretionary accumulator.
#
# These are three separate tests because one substring test was wrong in both
# directions at once. It discarded real holders whose name merely contained a
# short word: "lp" also matches Alpaca, Delphi, Help and Zilp, "pool" also
# matches Poolside, "dead" also matches Deadpool, "bridge" also matches
# Bridgewater, and "null" also matches Null Labs. At the same time it let the
# burn address through, because it only ever read a provider-supplied label and
# that address is normally unlabelled, so it was being recorded as a holder
# holding 44.6% of FLOKI and 40% of SFP.
#
# The burn and zero addresses are therefore recognised by value, which no
# provider naming can get wrong, and labels are matched on whole tokens rather
# than as substrings. Provider-supplied protocol brand and role names stay in
# the list: a holder label is a name tag for an address, so a protocol name
# there means that protocol's own contract rather than a person.

INFRA_HOLDER_ADDRESSES = frozenset({
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000000",
})

INFRA_HOLDER_TYPES = frozenset({
    "contract", "exchange", "lp", "liquidity_pool", "burn",
    "bridge", "pool", "vault", "staking", "treasury",
})

INFRA_HOLDER_LABEL_TOKENS = frozenset({
    "exchange", "binance", "coinbase", "kraken", "okx", "bybit",
    "gate", "gateio", "bitget", "mexc", "kucoin", "bitfinex",
    "uniswap", "pancake", "pancakeswap", "router", "routers",
    "liquidity", "liquiditypool", "bridge", "burn", "burnaddress",
    "deadaddress", "nulladdress", "staking", "treasury", "contract",
})


def _is_infra_holder(wallet, label, holder_type):
    """True for a holder that cannot make a discretionary accumulation decision.

    Normalising happens here rather than at the call site. A helper that only
    works while its caller remembers to lowercase fails open, which here means
    quietly admitting exchange, bridge and LP wallets as smart money.
    """
    if str(wallet or "").lower() in INFRA_HOLDER_ADDRESSES:
        return True
    if str(holder_type or "").lower() in INFRA_HOLDER_TYPES:
        return True
    tokens = set(re.split(r"[^a-z0-9]+", str(label or "").lower()))
    return bool(tokens & INFRA_HOLDER_LABEL_TOKENS)


def goldrush_get(path, params=None):
    """Read-only multichain wallet/token data. GoldRush never labels a transfer as a buy/sell here.

    Returns ``[]`` when the provider genuinely answered with no holders and
    ``None`` when the request did not deliver. Resolving several contracts per
    candidate raises request volume, so throttling, transient 5xx and transport
    errors are retried once; a definitive answer such as 404, 401 or 403 is not
    retried, because spending a request on it cannot change the outcome.
    Otherwise a transport blip would be recorded as an honest "provider returned
    nothing" coverage gap when no such answer ever arrived.

    The outcome is also recorded in ``_GOLDRUSH_OUTCOMES`` so the coverage report
    can name what actually happened instead of assuming an empty holder list.
    """
    if not GOLDRUSH_API_KEY:
        _GOLDRUSH_OUTCOMES[path] = GOLDRUSH_OUTCOME_NOT_CONFIGURED
        return None
    for attempt in range(2):
        retry = False
        try:
            r = session.get(
                GOLDRUSH_BASE + path,
                params=params or {},
                headers={"Authorization": f"Bearer {GOLDRUSH_API_KEY}", "accept": "application/json"},
                timeout=30,
            )
            status = r.status_code
            if status in GOLDRUSH_TRANSIENT_STATUS:
                retry = attempt == 0
                if not retry:
                    print(f"GoldRush warning: HTTP {status} for {path}")
                    _GOLDRUSH_OUTCOMES[path] = GOLDRUSH_OUTCOME_UNAVAILABLE
                    return None
            elif status >= 400:
                # Definitive: unknown token, or the chain is not on this plan.
                print(f"GoldRush warning: HTTP {status} for {path}")
                _GOLDRUSH_OUTCOMES[path] = (
                    GOLDRUSH_OUTCOME_UNKNOWN_TOKEN if status == 404 else GOLDRUSH_OUTCOME_UNAVAILABLE
                )
                return None
            else:
                try:
                    payload = r.json()
                except ValueError as e:
                    print(f"GoldRush warning: malformed response for {path}: {e}")
                    _GOLDRUSH_OUTCOMES[path] = GOLDRUSH_OUTCOME_UNAVAILABLE
                    return None
                items = (payload.get("data") or {}).get("items", [])
                _GOLDRUSH_OUTCOMES[path] = (
                    GOLDRUSH_OUTCOME_OK if items else GOLDRUSH_OUTCOME_EMPTY
                )
                return items
        except requests.RequestException as e:
            retry = attempt == 0
            if not retry:
                print(f"GoldRush warning: {e}")
                _GOLDRUSH_OUTCOMES[path] = GOLDRUSH_OUTCOME_UNAVAILABLE
                return None
        if retry:
            time.sleep(1.0)
    return None


# Provenance for the 7-day flow fields on a project layer. The two providers
# measure different populations, so the source is always stated explicitly and
# never silently mixed.
FLOW_PROVIDER_SOLSCAN = "Solscan-token"
FLOW_PROVIDER_GMGN = "GMGN-smart-money"
FLOW_SEMANTICS_TOKEN_FLOW = "all-participant-token-flow"
FLOW_SEMANTICS_SMART_MONEY = "provider-labelled-smart-money-trades"

GMGN_HISTORY_FILE = Path("gmgn_wallet_history.json")
GMGN_FLOW_WINDOW_SECONDS = 7 * 24 * 60 * 60

# Every reason the EVM project layer can be absent. Coverage gaps are recorded
# with one of these so no candidate is silently missing project evidence.
PROJECT_LAYER_MISSING_REASONS = (
    "no_contract_mapping",
    "no_token_address",
    "unsupported_chain",
    "provider_empty_response",
    "provider_holders_unusable",
    "provider_unknown_token",
    "provider_unavailable",
    "provider_not_queried",
    "provider_no_project_evidence",
)

# Upper bound on contracts probed per candidate. GoldRush calls are serial, so
# this keeps the 30-minute workflow inside its time budget.
MAX_CONTRACTS_PER_COIN = 3

# CMC platform name -> Covalent chain slug. GoldRush is the Covalent API, so
# these must be Covalent slugs. "polygon" previously mapped to "matic-mainnet",
# which is not a Covalent chain, so every Polygon token silently returned an
# empty holder map and lost its project layer.
COVALENT_CHAIN_BY_PLATFORM = {
    "ethereum": "eth-mainnet",
    "bnb smart chain (bep20)": "bsc-mainnet",
    "bnb smart chain (bep-20)": "bsc-mainnet",
    "bnb smart chain": "bsc-mainnet",
    "bsc": "bsc-mainnet",
    "polygon": "polygon-mainnet",
    "polygon pos": "polygon-mainnet",
    "matic": "polygon-mainnet",
    "polygon zkevm": "polygonzkevm-mainnet",
    "arbitrum one": "arbitrum-mainnet",
    "arbitrum": "arbitrum-mainnet",
    "optimism": "optimism-mainnet",
    "op mainnet": "optimism-mainnet",
    "base": "base-mainnet",
    "avalanche c-chain": "avalanche-mainnet",
    "avalanche": "avalanche-mainnet",
    "gnosis": "gnosis-mainnet",
    "xdai": "gnosis-mainnet",
    "fantom": "fantom-mainnet",
    "opera": "fantom-mainnet",
    "celo": "celo-mainnet",
    "moonbeam": "moonbeam-mainnet",
    "moonriver": "moonriver-mainnet",
    "klaytn": "klaytn-mainnet",
    "linea": "linea-mainnet",
    "scroll": "scroll-mainnet",
    "zksync": "zksync-mainnet",
    "zksync era": "zksync-mainnet",
    "blast": "blast-mainnet",
    "mantle": "mantle-mainnet",
    "sonic": "sonic-mainnet",
    "berachain": "berachain-mainnet",
    "unichain": "unichain-mainnet",
    "world chain": "world-chain-mainnet",
    "hyperevm": "hyperevm-mainnet",
    "hyperliquid": "hyperevm-mainnet",
    "monad": "monad-mainnet",
    "sei": "sei-mainnet",
    "sei network": "sei-mainnet",
    "story": "story-mainnet",
    "abstract": "abstract-mainnet",
    "apechain": "apechain-mainnet",
    "fraxtal": "fraxtal-mainnet",
    "zora": "zora-mainnet",
    "taiko": "taiko-mainnet",
    "ink": "ink-mainnet",
    "lisk": "lisk-mainnet",
    "metis": "metis-mainnet",
    "cronos": "cronos-mainnet",
    "aurora": "aurora-mainnet",
    "opbnb": "opbnb-mainnet",
    "boba": "boba-mainnet",
    "soneium": "soneium-mainnet",
    "plume": "plume-mainnet",
    "sophon": "sophon-mainnet",
    "zetachain": "zetachain-mainnet",
    "telos": "telos-mainnet",
    "rootstock": "rootstock-mainnet",
    "harmony": "harmony-mainnet",
    "tron": "tron-mainnet",
    "trc20": "tron-mainnet",
}


def _platform_key(name):
    return " ".join(str(name or "").split()).lower()


def _platform_entries(coin):
    """Every CMC platform object a listing payload carries.

    CMC exposes the primary chain under ``platform`` and, on some payloads, a
    full list under ``platforms``. Reading only the single primary object left
    most multi-chain tokens with no contract at all.
    """
    entries = []
    for key in ("platform", "platforms"):
        value = (coin or {}).get(key)
        if isinstance(value, dict):
            entries.append(value)
        elif isinstance(value, list):
            entries.extend(x for x in value if isinstance(x, dict))
    return entries


def _contract_entries(coin):
    """Return ``(contracts, missing_reason)`` for a CMC listing payload.

    ``missing_reason`` is one of PROJECT_LAYER_MISSING_REASONS and is None
    whenever at least one supported contract resolved.
    """
    entries = _platform_entries(coin)
    if not entries:
        return [], "no_contract_mapping"

    contracts = []
    saw_address = False
    saw_unsupported = False
    for platform in entries:
        address = platform.get("token_address") or platform.get("tokenAddress")
        if not address:
            continue
        saw_address = True
        chain = COVALENT_CHAIN_BY_PLATFORM.get(_platform_key(platform.get("name")))
        if not chain:
            saw_unsupported = True
            continue
        pair = (chain, str(address))
        if pair not in contracts:
            contracts.append(pair)
        if len(contracts) >= MAX_CONTRACTS_PER_COIN:
            break

    if contracts:
        return contracts, None
    if not saw_address:
        return [], "no_token_address"
    if saw_unsupported:
        return [], "unsupported_chain"
    return [], "no_contract_mapping"


def coin_contracts(coin):
    """Return CMC platform contract mappings when present in the listing payload."""
    return _contract_entries(coin)[0]


def project_layer_missing_reason(coin):
    """Classify exactly why an EVM candidate has no project layer.

    A contract that resolved but produced no layer has several very different
    causes, and only one of them is a real gap in what we know about the asset.
    A provider that answered with no holders means the evidence does not exist
    upstream. A 404 means the provider does not carry that token at all, and a
    throttled, unauthorised or dropped request means nothing was ever learned
    about it. Reporting the last two as "the provider returned nothing" states
    something about the asset that no answer ever supported, and would let a bad
    run quietly become a permanent claim.

    The recorded outcome is read back rather than re-requested, so classifying a
    gap costs no extra API call. A provider that answered and was then filtered
    down to nothing by the scanner's own rules is reported separately again,
    because that gap was created here rather than found there.
    """
    contracts, reason = _contract_entries(coin or {})
    if not contracts:
        return reason

    outcomes = [
        _GOLDRUSH_OUTCOMES.get(_holders_path(chain, address))
        for chain, address in contracts
    ]
    if GOLDRUSH_OUTCOME_EMPTY in outcomes:
        return "provider_empty_response"
    if GOLDRUSH_OUTCOME_UNKNOWN_TOKEN in outcomes:
        return "provider_unknown_token"
    if GOLDRUSH_OUTCOME_UNAVAILABLE in outcomes:
        return "provider_unavailable"
    if GOLDRUSH_OUTCOME_UNUSABLE in outcomes:
        # The provider answered and not one row could be read. That gap is ours.
        return "provider_holders_unusable"
    return "provider_not_queried"


def project_layer_reason_for_layers(coin, layers):
    """Return a coverage reason whenever no layer contributes scoreable project evidence.

    A provider adapter can return a structurally valid layer whose project
    metrics are all absent or zero. Such a layer is not project coverage under
    the same rule used by confluence_engine, and must not be recorded as a
    successful project layer with a null missing reason.
    """
    fields = ("buy_sell_ratio_7d", "buyers_7d", "top5_holder_pct", "top20_holder_pct")
    for layer in layers or []:
        if not isinstance(layer, dict):
            continue
        for field in fields:
            value = layer.get(field)
            if value is None:
                continue
            numeric = _safe_float(value)
            # NaN and infinities are malformed provider values, not evidence.
            if math.isfinite(numeric) and numeric != 0:
                return None

    reason = project_layer_missing_reason(coin)
    if layers and reason == "provider_not_queried":
        return "provider_no_project_evidence"
    return reason


def _safe_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


_GMGN_HISTORY_CACHE = []


def _gmgn_history():
    """Load the persisted GMGN trade history once per process.

    A missing or unreadable artifact degrades to "no flow evidence" rather than
    failing the scan.
    """
    if _GMGN_HISTORY_CACHE:
        return _GMGN_HISTORY_CACHE[0]
    history = {}
    try:
        if GMGN_HISTORY_FILE.exists():
            loaded = json.loads(GMGN_HISTORY_FILE.read_text())
            if isinstance(loaded, dict):
                history = loaded
    except (OSError, ValueError) as e:
        print(f"GMGN history warning: {e}")
        history = {}
    _GMGN_HISTORY_CACHE.append(history)
    return history


def gmgn_flow_7d(history, symbol, now_ts, window_seconds=GMGN_FLOW_WINDOW_SECONDS):
    """Aggregate GMGN's own labelled buy/sell trades for one symbol over 7 days.

    GMGN classifies the side of every smart-money trade, so this is genuine
    provider-labelled flow rather than an inference from raw transfers, which
    this engine deliberately never performs. ``amount_usd`` supplies the ratio
    and buyers/sellers are distinct wallets, so a single wallet cannot inflate
    participation.

    Persisted rows predate chain capture and carry an empty ``chain``, so this
    aggregate is symbol-only. It may therefore only be attached to a layer
    already proven to be EVM (a GoldRush contract layer) and never to a Solscan
    layer, where Solscan's own all-participant flow is authoritative.
    """
    target = str(symbol or "").upper()
    if not target:
        return {}
    cutoff = int(now_ts) - int(window_seconds)
    buyers = set()
    sellers = set()
    buy_usd = 0.0
    sell_usd = 0.0
    for wallet, rows in (history or {}).items():
        if not wallet:
            continue
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            if str(row.get("symbol") or "").upper() != target:
                continue
            try:
                ts = int(row.get("trade_timestamp") or row.get("timestamp") or 0)
            except (TypeError, ValueError):
                continue
            if ts < cutoff:
                continue
            side = str(row.get("side") or "").lower()
            if side == "buy":
                buyers.add(wallet)
                buy_usd += _safe_float(row.get("amount_usd"))
            elif side == "sell":
                sellers.add(wallet)
                sell_usd += _safe_float(row.get("amount_usd"))
    if not buyers and not sellers:
        return {}
    return {
        "buy_sell_ratio_7d": (buy_usd / sell_usd) if sell_usd > 0 else None,
        "buyers_7d": len(buyers),
        "sellers_7d": len(sellers),
        "flow_provider": FLOW_PROVIDER_GMGN,
        "flow_semantics": FLOW_SEMANTICS_SMART_MONEY,
    }


def gmgn_flow_for_symbol(symbol, now_ts=None):
    """Legacy symbol-only flow; retained for diagnostics, never used for scoring."""
    now = now_ts or int(datetime.now(timezone.utc).timestamp())
    return gmgn_flow_7d(_gmgn_history(), symbol, now)


_GMGN_CHAIN_ALIASES = {
    "eth": "eth", "ethereum": "eth", "eth-mainnet": "eth",
    "bsc": "bsc", "bnb": "bsc", "bsc-mainnet": "bsc",
    "base": "base", "base-mainnet": "base",
    "sol": "sol", "solana": "sol", "solana mainnet": "sol",
}


def _gmgn_chain_key(value):
    key = _platform_key(value)
    return _GMGN_CHAIN_ALIASES.get(key, "")


_GMGN_CONTRACT_FLOW_INDEX = {}


def _gmgn_contract_flow_index(window_seconds=GMGN_FLOW_WINDOW_SECONDS, now_ts=None):
    """Build one bounded exact-contract index per scanner process, not per coin."""
    cache_key = (int(window_seconds), int(now_ts) if now_ts is not None else "scan")
    if cache_key in _GMGN_CONTRACT_FLOW_INDEX:
        return _GMGN_CONTRACT_FLOW_INDEX[cache_key]
    now = int(now_ts or datetime.now(timezone.utc).timestamp())
    cutoff = now - int(window_seconds)
    index = {}
    for wallet, rows in (_gmgn_history() or {}).items():
        if not wallet:
            continue
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            chain = _gmgn_chain_key(row.get("chain"))
            address = str(row.get("address") or row.get("base_address") or row.get("token_address") or "").strip()
            if not chain or not address:
                continue
            if chain != "sol":
                address = address.lower()
            ts = whv.event_ts(row)
            if ts < cutoff or ts > now or ts <= 0:
                continue
            side = whv.event_side(row)
            amount = whv.event_usd(row)
            if amount <= 0 or side not in ("buy", "sell"):
                continue
            key = (chain, address)
            entry = index.setdefault(key, {
                "buyers": set(), "sellers": set(),
                "buy_usd": 0.0, "sell_usd": 0.0, "rows": 0,
            })
            identity = str(wallet).lower()
            entry["rows"] += 1
            if side == "buy":
                entry["buyers"].add(identity)
                entry["buy_usd"] += amount
            else:
                entry["sellers"].add(identity)
                entry["sell_usd"] += amount
    _GMGN_CONTRACT_FLOW_INDEX[cache_key] = index
    return index


def gmgn_flow_for_coin(coin, now_ts=None, window_seconds=GMGN_FLOW_WINDOW_SECONDS):
    """Exact-contract GMGN flow; ambiguous symbol-only rows are never joined.

    A single index is built per process and matched by canonical chain+contract,
    so the fallback remains inexpensive across the 300-asset futures universe.
    """
    contracts = set()
    for platform in _platform_entries(coin or {}):
        name = _platform_key(platform.get("name"))
        address = str(platform.get("token_address") or platform.get("tokenAddress") or "").strip()
        if not address:
            continue
        covalent_chain = COVALENT_CHAIN_BY_PLATFORM.get(name)
        chain = _gmgn_chain_key(covalent_chain or name)
        if not chain:
            continue
        if chain != "sol":
            address = address.lower()
        contracts.add((chain, address))
    if not contracts:
        return {}

    index = _gmgn_contract_flow_index(window_seconds, now_ts=now_ts)
    buyers, sellers = set(), set()
    buy_usd = sell_usd = 0.0
    matched_rows = 0
    for chain, address in contracts:
        entry = index.get((chain, address))
        if not entry:
            continue
        buyers.update((chain, wallet) for wallet in entry["buyers"])
        sellers.update((chain, wallet) for wallet in entry["sellers"])
        buy_usd += entry["buy_usd"]
        sell_usd += entry["sell_usd"]
        matched_rows += entry["rows"]
    if not matched_rows:
        return {}
    return {
        "chain": sorted({chain for chain, _ in contracts}),
        "mint": None,
        "buy_sell_ratio_7d": round(buy_usd / sell_usd, 6) if sell_usd > 0 else None,
        "buyers_7d": len(buyers),
        "sellers_7d": len(sellers),
        "buy_volume_7d": round(buy_usd, 2),
        "sell_volume_7d": round(sell_usd, 2),
        "flow_provider": FLOW_PROVIDER_GMGN,
        "flow_semantics": FLOW_SEMANTICS_SMART_MONEY,
        "flow_identity": "chain+contract",
        "flow_matched_rows": matched_rows,
        "provider": "GMGN-exact-contract-flow",
        "holders": [],
    }


def _project_evidence_strength(layer):
    """Rank a project layer by how much scoring evidence it can actually carry.

    A thin provider layer must never replace a richer one for the same asset.
    Previously ``apply_wallet_signals`` overwrote unconditionally, so a
    flow-less GoldRush layer could erase real Solscan token flow purely
    depending on iteration order.
    """
    if not layer:
        return -1
    strength = 0
    if layer.get("buy_sell_ratio_7d") is not None:
        strength += 4
    if int(layer.get("buyers_7d") or 0):
        strength += 1
    if int(layer.get("sellers_7d") or 0):
        strength += 1
    if layer.get("top5_holder_pct"):
        strength += 1
    if layer.get("top20_holder_pct"):
        strength += 1
    # Solscan's flow is all-participant token flow, so it outranks smart-money
    # flow for the same asset.
    if layer.get("flow_provider") == FLOW_PROVIDER_SOLSCAN:
        strength += 2
    return strength


def goldrush_wallet_layer(coin):
    """Holder-map layer for EVM assets.

    GoldRush's token_holders_v2 response carries concentration but never labels
    a transfer as a buy or sell, so we never infer flow from raw transfers.
    The three 7-day flow fields are instead filled from GMGN's own
    provider-labelled smart-money trades matched on the exact chain+contract,
    which makes the project bucket usable when a holder-map provider is down
    without joining unrelated tokens that happen to share a symbol.

    Concentration is measured across every row the provider returned, and
    infrastructure is removed only from the smart-money holder list. Measuring
    concentration after the removal would understate it, and understated
    concentration is rewarded, so a protocol that parks its own supply in its
    own contracts would score better than one holding it in a wallet.
    """
    if not GOLDRUSH_API_KEY:
        return {}
    contracts = coin_contracts(coin)
    if not contracts:
        return {}

    best = {}
    for chain, address in contracts:
        path = _holders_path(chain, address)
        items = goldrush_get(path, {"page-size": 20, "page-number": 0})
        if not items:
            continue

        ranked = []
        for h in items[:20]:
            wallet = h.get("address") or h.get("wallet_address") or h.get("walletAddress")
            if not wallet:
                continue
            label = h.get("label") or h.get("name") or h.get("contract_name") or h.get("contractName") or ""
            holder_type = h.get("type") or h.get("entity_type") or ""
            ranked.append({
                "wallet": wallet,
                "symbol": coin.get("symbol"),
                "mint": address,
                "chain": chain,
                "rank": h.get("rank"),
                "percentage": h.get("percentage_relative_to_total_supply") or h.get("percentage"),
                "value": h.get("balance_quote") or h.get("value_quote"),
                "label": str(label).lower(),
                "holder_type": str(holder_type).lower(),
                "timestamp": int(datetime.now(timezone.utc).timestamp()),
            })
        if not ranked:
            _GOLDRUSH_OUTCOMES[path] = GOLDRUSH_OUTCOME_UNUSABLE
            continue

        # Holder-map data and GMGN flow are kept separate: GMGN flow is joined
        # by exact chain+contract, never by symbol.
        flow = gmgn_flow_for_coin(coin)
        best = {
            "chain": chain,
            "mint": address,
            "symbol": coin.get("symbol"),
            "holders": [
                x for x in ranked
                if not _is_infra_holder(x["wallet"], x["label"], x["holder_type"])
            ],
            "top5_holder_pct": sum(_safe_float(x.get("percentage")) for x in ranked[:5]),
            "top20_holder_pct": sum(_safe_float(x.get("percentage")) for x in ranked[:20]),
            "buy_sell_ratio_7d": flow.get("buy_sell_ratio_7d"),
            "buyers_7d": int(flow.get("buyers_7d") or 0),
            "sellers_7d": int(flow.get("sellers_7d") or 0),
            "flow_provider": flow.get("flow_provider"),
            "flow_semantics": flow.get("flow_semantics"),
            "provider": "GoldRush",
        }
        break
    return best


def update_wallet_history(layer_results):
    """Persist a compact wallet history without growing the repo indefinitely.

    Holder scans can contain hundreds of wallets per asset every 30m. Storing
    every unchanged snapshot makes the history exceed GitHub's 100 MiB limit.
    Keep the top 25 holders per asset and record a new snapshot for the same
    wallet/asset at most once every 2 hours. Older rows remain capped at 200.
    """
    try:
        history = json.loads(WALLET_HISTORY_FILE.read_text()) if WALLET_HISTORY_FILE.exists() else {}
    except Exception:
        history = {}

    now = int(datetime.now(timezone.utc).timestamp())
    min_interval = 2 * 3600
    max_holders_per_asset = 25

    for result in layer_results:
        for holder in result.get("holders", [])[:max_holders_per_asset]:
            wallet = holder.get("wallet")
            symbol = result.get("symbol")
            mint = result.get("mint")
            if not wallet or not symbol:
                continue

            rows = history.setdefault(wallet, [])
            recent = None
            for row in reversed(rows):
                if row.get("symbol") == symbol and (not mint or row.get("mint") == mint):
                    recent = row
                    break

            if recent and now - int(recent.get("timestamp", 0) or 0) < min_interval:
                continue

            rows.append({
                "timestamp": now,
                "symbol": symbol,
                "mint": mint,
                "rank": holder.get("rank"),
                "percentage": holder.get("percentage"),
                "balance": holder.get("balance"),
                "total_supply": holder.get("total_supply"),
                "value": holder.get("value"),
                "chain": holder.get("chain") or result.get("chain"),
                "price_usd": result.get("price_usd"),
            })
            history[wallet] = rows[-200:]

    # Global safety compaction: keep only the newest 80 observations per wallet.
    # This prevents old high-frequency history from ever crossing GitHub's 100 MiB limit.
    for wallet, rows in list(history.items()):
        rows = sorted(rows, key=lambda r: int(r.get("timestamp", 0) or 0))
        history[wallet] = rows[-80:]
        if not history[wallet]:
            history.pop(wallet, None)

    WALLET_HISTORY_FILE.write_text(json.dumps(history, separators=(",", ":")))
    return history

def wallet_overlap(history, symbol):
    matches = []
    for wallet, rows in history.items():
        symbols = {r.get("symbol") for r in rows if r.get("symbol")}
        if symbol in symbols and len(symbols) >= 2:
            matches.append(wallet)
    return len(matches)


def apply_wallet_signals(result, layer):
    if not layer:
        return result

    # A weaker layer must never overwrite a richer one for the same asset.
    # Ties keep the layer already in place, and the caller collects Solscan
    # first, so all-participant token flow wins over smart-money flow.
    existing = result.get("wallet")
    if existing and _project_evidence_strength(existing) >= _project_evidence_strength(layer):
        return result

    result["wallet"] = layer
    score = result["score"]
    reasons = result["reasons"]

    ratio = layer.get("buy_sell_ratio_7d")
    if ratio is not None and ratio > 1.10:
        score += 12
        reasons.append("GMGN/on-chain buy>sell 7d")
    if layer.get("buyers_7d", 0) > layer.get("sellers_7d", 0):
        score += 6
        reasons.append("buyers > sellers 7d")
    if layer.get("top20_holder_pct", 0) > 0:
        score += 2
        reasons.append("holder map available")

    result["score"] = round(score, 1)
    return result



GMGN_API_KEY = os.environ.get("GMGN_API_KEY", "")

def _history_sort_timestamp(value):
    value = (value.get("timestamp") or value.get("trade_timestamp")) if isinstance(value, dict) else value
    try:
        number = int(float(value or 0))
    except (TypeError, ValueError):
        try:
            number = int(datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
        except (TypeError, ValueError, OverflowError):
            return 0
    return number // 1000 if number > 10**12 else number


def _gmgn_history_key(row):
    chain = str(row.get("chain") or "").strip().lower()
    tx_hash = str(row.get("transaction_hash") or row.get("tx_hash") or row.get("id") or "").strip().lower()
    if tx_hash:
        return ("tx", chain, tx_hash)
    address = str(row.get("address") or row.get("base_address") or "").strip()
    if chain in ("eth", "ethereum", "bsc", "bnb", "base"):
        address = address.lower()
    return (
        "fallback",
        _history_sort_timestamp(row),
        chain,
        address,
        str(row.get("symbol") or "").upper(),
        str(row.get("side") or "").lower(),
        round(float(row.get("amount_usd") or 0), 8),
        round(float(row.get("price_usd") or row.get("price") or 0), 12),
    )


def _trade_price(trade):
    for key in ("price_usd", "price", "base_price", "token_price", "priceUsd"):
        try:
            value = float(trade.get(key))
            if value > 0:
                return value
        except (TypeError, ValueError):
            pass
    return None

def _historical_wallet_reputation(gmgn_history, futures_history):
    profiles = {}
    now_ts = int(datetime.now(timezone.utc).timestamp())
    for wallet, rows in gmgn_history.items():
        by_asset = {}
        for r in rows:
            if str(r.get("side") or "").lower() != "buy":
                continue
            symbol = str(r.get("symbol") or "").upper()
            pair = f"{symbol}USDT"
            if not symbol or pair not in futures_history:
                continue
            by_asset.setdefault((symbol, pair), []).append(r)
        wins = []
        attempts = 0
        for (symbol, pair), buys in by_asset.items():
            daily = sorted(futures_history.get(pair, []), key=lambda x: int(x.get("timestamp", 0)))
            for buy in sorted(buys, key=lambda x: int(x.get("timestamp") or 0))[-8:]:
                ts = int(buy.get("timestamp") or 0)
                if ts <= 0 or ts > now_ts:
                    continue
                before = [x for x in daily if int(x.get("timestamp", 0)) <= ts + 36*3600 and x.get("price")]
                if not before:
                    continue
                entry = before[-1]
                entry_price = float(buy.get("price_usd") or buy.get("price") or entry.get("price") or 0)
                if entry_price <= 0:
                    continue
                attempts += 1
                end_ts = min(ts + 14*86400, now_ts)
                future = [x for x in daily if ts <= int(x.get("timestamp", 0)) <= end_ts and x.get("price")]
                if len(future) < 2:
                    continue
                peak_row = max(future, key=lambda x: float(x.get("price") or 0))
                peak = float(peak_row.get("price") or 0)
                gain = (peak / entry_price - 1) * 100
                days = max(0.0, (int(peak_row.get("timestamp", ts)) - ts) / 86400)
                if gain >= 15:
                    wins.append({"symbol": symbol, "gain": round(gain, 1), "days_to_peak": round(days, 1), "buy_ts": ts})
        if attempts:
            profiles[wallet] = {
                "attempts": attempts,
                "wins": len(wins),
                "win_rate": round(len(wins) / attempts * 100, 1),
                "wins_detail": sorted(wins, key=lambda x: x["gain"], reverse=True)[:10],
                "proven": len(wins) >= 2 or (wins and max(x["gain"] for x in wins) >= 30),
            }
    return profiles

def gmgn_enrichment():
    """Build the Smart Money layer and persist cross-asset wallet history.

    Current-scan overlap is useful, but the Fil strategy also needs wallets
    that bought other assets in previous scans. Retain the lifetime GMGN trade
    archive and calculate overlap/status from current and persisted observations.
    The history file is compressed by the workflow for repository storage. This
    is additive: a strong Smart Money
    candidate is never removed just because historical wallet data is absent.
    """
    if not GMGN_API_KEY:
        return {}
    try:
        from gmgn_layer import run_gmgn, build_signals, with_chain_context, load_history

        # The same canonical loader merges completed cursor Backfills with the
        # live collector history. Partial checkpoints are never analysis input.
        gmgn_history = load_history(include_backfill=True)
        history_path = Path("gmgn_wallet_history.json")

        now_ts = int(datetime.now(timezone.utc).timestamp())
        trades = []
        for chain in ('sol', 'bsc', 'base', 'eth'):
            trades.extend(with_chain_context(run_gmgn(chain), chain))

        # Persist raw GMGN observations by wallet without a time-based cutoff.
        # The workflow compresses the lifetime archive before committing it.
        for trade in trades:
            wallet = whv.wallet_identity(trade.get('maker'))
            symbol = ((trade.get('base_token') or {}).get('symbol') or '').upper()
            if not wallet or not symbol:
                continue
            trade_ts = int(trade.get('timestamp') or now_ts)
            gmgn_history.setdefault(wallet, []).append({
                'timestamp': trade_ts,
                'trade_timestamp': trade.get('trade_timestamp') or trade_ts,
                'chain': trade.get('chain') or '',
                'address': trade.get('base_address') or '',
                'transaction_hash': trade.get('transaction_hash') or trade.get('tx_hash') or trade.get('id') or '',
                'symbol': symbol,
                'side': str(trade.get('side') or '').lower(),
                'amount_usd': float(trade.get('amount_usd') or 0),
                'is_open_or_close': trade.get('is_open_or_close'),
                'maker_info': trade.get('maker_info') or {},
                'price_usd': _trade_price(trade),
                'price_change': trade.get('price_change'),
            })

        # Deduplicate exact events without collapsing distinct transactions.
        for wallet, rows in list(gmgn_history.items()):
            dedup = {}
            for row in rows:
                key = _gmgn_history_key(row)
                if key in dedup:
                    dedup[key] = whv.merge_history_record(dedup[key], row)
                else:
                    dedup[key] = row
            rows = sorted(dedup.values(), key=_history_sort_timestamp)
            gmgn_history[wallet] = rows
        gmgn_history = {w: rows for w, rows in gmgn_history.items() if rows}

        # Do not overwrite a populated history file with an empty snapshot
        # when GMGN is temporarily unavailable or returns no rows.
        if trades or not gmgn_history:
            try:
                history_path.write_text(json.dumps(gmgn_history, indent=2))
            except Exception as e:
                print(f"GMGN history save warning: {e}")
        else:
            print("GMGN history preserved: current feed returned no trades.")

        signals = build_signals(trades)

        futures_history = load_futures_history()
        reputation = _historical_wallet_reputation(gmgn_history, futures_history)
        for signal in signals:
            proven = []
            for wallet in signal.get('wallets') or []:
                profile = reputation.get(whv.wallet_identity(wallet))
                if profile and profile.get('proven'):
                    proven.append({"wallet": wallet, **profile})
            signal['proven_wallets'] = proven
            signal['proven_wallet_count'] = len(proven)
            if proven:
                signal['reputation_wins'] = sum(int(x.get('wins', 0)) for x in proven)
                signal['reputation_attempts'] = sum(int(x.get('attempts', 0)) for x in proven)
                signal['reputation_win_rate'] = round(
                    signal['reputation_wins'] / signal['reputation_attempts'] * 100, 1
                ) if signal['reputation_attempts'] else None
                details = [d for x in proven for d in x.get('wins_detail', [])]
                signal['reputation_days_to_peak'] = round(
                    sum(d.get('days_to_peak', 0) for d in details) / len(details), 1
                ) if details else None
                signal['reasons'] = list(signal.get('reasons') or [])
                signal['reasons'].append(f"proven wallet trail {len(proven)}")

        # Build the cross-asset wallet map from current trades + all
        # persisted GMGN observations.
        wallet_asset_rows = {}
        for wallet, rows in gmgn_history.items():
            for row in rows:
                symbol = str(row.get('symbol') or '').upper()
                if symbol:
                    wallet_asset_rows.setdefault((wallet, symbol), []).append(row)

        common_by_symbol = {}
        common_rows = []
        for wallet, rows in gmgn_history.items():
            buy_assets = sorted({
                str(r.get('symbol') or '').upper()
                for r in rows
                if str(r.get('side') or '').lower() == 'buy' and r.get('symbol')
            })
            if len(buy_assets) < 2:
                continue

            common_rows.append({
                'wallet': wallet,
                'assets': buy_assets,
                'asset_count': len(buy_assets),
            })

            for symbol in buy_assets:
                asset_rows = wallet_asset_rows.get((wallet, symbol), [])
                buys = [r for r in asset_rows if str(r.get('side') or '').lower() == 'buy']
                sells = [r for r in asset_rows if str(r.get('side') or '').lower() == 'sell']
                latest = max(asset_rows, key=lambda r: int(r.get('timestamp') or 0)) if asset_rows else {}
                latest_side = str(latest.get('side') or '').lower()

                if latest_side == 'buy':
                    status = '🟢 خرید و نگهداری محتمل'
                elif sells and len(sells) < len(buys):
                    status = '🟡 فروش جزئی'
                elif sells:
                    status = '🔴 خروج/توزیع'
                else:
                    status = '⚪ نامشخص'

                common_by_symbol.setdefault(symbol, []).append({
                    'wallet': wallet,
                    'assets': buy_assets,
                    'asset_count': len(buy_assets),
                    'status': status,
                    'buy_count': len(buys),
                    'sell_count': len(sells),
                    'last_trade_ts': int(latest.get('timestamp') or 0),
                    'latest_side': latest_side,
                })

        # Prefer wallets that are active on multiple assets and keep the
        # strongest status information available for each symbol.
        common_rows.sort(key=lambda x: (x.get('asset_count', 0), x.get('wallet', '')), reverse=True)

        best = {}
        for row in signals:
            symbol = str(row.get('symbol') or '').upper()
            if not symbol:
                continue

            rows = common_by_symbol.get(symbol, [])
            row['common_wallets'] = rows
            row['common_wallet_count'] = len(rows)
            row['common_assets'] = sorted({
                asset
                for item in rows
                for asset in item.get('assets', [])
                if asset != symbol
            })

            # Historical overlap is deliberately additive. It is not a hard
            # filter and does not replace GMGN's current Smart Money signal.
            if len(rows) >= 2:
                row['reasons'] = list(row.get('reasons') or [])
                row['reasons'].append(f'wallet convergence {len(rows)}')
                row['score'] = float(row.get('score') or 0) + min(12, 3 * len(rows))

            if row.get('score', 0) > best.get(symbol, {}).get('score', -1):
                best[symbol] = row

        best['__COMMON_WALLETS__'] = common_rows
        best['__COMMON_WALLET_STATES__'] = common_by_symbol
        return best
    except Exception as e:
        print(f'GMGN enrichment warning: {e}')
        return {}

def apply_gmgn_signals(result, signal):
    if not signal: return
    result["gmgn"] = signal
    score, reasons = result["score"], result["reasons"]
    wallets = len(signal.get("wallets") or [])
    buys = int(signal.get("buy_count", 0) or 0)
    opens = int(signal.get("opens", 0) or 0)
    buy_usd = float(signal.get("buy_usd", 0) or 0)
    overlap = int(signal.get("overlap", 0) or 0)
    proven = int(signal.get("proven_wallet_count", 0) or 0)
    week_change = result.get("ch7")
    early_price = float(result.get("ch24") or 0) <= 8 and (week_change is None or float(week_change) <= 20)
    if proven and early_price:
        score += min(20, 10 + proven * 5)
        reasons.append(f"ردپای {proven} ولت معتبر قبل از پامپ")
    if buys: score += min(8, 4 + buys); reasons.append(f"خرید اسمارت‌مانی GMGN: {buys}")
    if wallets >= 3: score += 8; reasons.append(f"{wallets} ولت اسمارت‌مانی GMGN")
    elif wallets == 2: score += 5; reasons.append("GMGN 2-wallet convergence")
    elif wallets == 1: score += 2; reasons.append("GMGN 1 Smart Money wallet")
    if opens: score += min(6, opens * 2); reasons.append(f"باز شدن پوزیشن در GMGN: {opens}")
    if buy_usd >= 10000: score += 7; reasons.append("خرید تجمیعی GMGN بیشتر از ۱۰هزار دلار")
    elif buy_usd >= 2500: score += 4; reasons.append("خرید تجمیعی GMGN بیشتر از ۲۵۰۰ دلار")
    if overlap >= 2: score += min(8, overlap * 2); reasons.append(f"همپوشانی ولت GMGN: {overlap}")
    result["score"] = round(score, 1)

def format_gmgn(x):
    g = x.get("gmgn") or {}
    if not g:
        return "GMGN: داده اسمارت‌مانی منطبق در دسترس نیست"
    common_count = int(g.get("common_wallet_count", 0) or 0)
    common_text = f" | 🔁 مشترک: {common_count}" if common_count else ""
    proven = int(g.get("proven_wallet_count", 0) or 0)
    trail = ""
    if proven:
        wins = int(g.get("reputation_wins", 0) or 0)
        attempts = int(g.get("reputation_attempts", 0) or 0)
        rate = g.get("reputation_win_rate")
        days = g.get("reputation_days_to_peak")
        trail = f" | 🧠 معتبر: {proven} ولت | سابقه موفق: {wins}/{attempts}"
        if rate is not None:
            trail += f" ({rate:.0f}%)"
        if days is not None:
            trail += f" | رشد بعد از ~{days:.1f} روز"
    return (
        f"🐋 GMGN: {int(g.get('buy_count', 0) or 0)} خرید | {len(g.get('wallets') or [])} ولت | "
        f"Buy ${float(g.get('buy_usd', 0) or 0):,.0f} | overlap {int(g.get('overlap', 0) or 0)}{common_text}{trail}"
    )

def _report_count(data, key, available=True):
    if not available:
        return "نامشخص"
    value = data.get(key)
    if value is None:
        return "نامشخص"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return "نامشخص"


def _report_number(value, suffix="", digits=1):
    if value is None:
        return "نامشخص"
    try:
        return f"{float(value):.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "نامشخص"


def candidate_status(x):
    state = str(x.get("pre_pump_state") or "")
    if state == "LATE_MOVE":
        return "حرکت انجام شده؛ برای ورود زودهنگام مناسب نیست"
    g = x.get("gmgn") or {}
    buys = int(g.get("buy_count", 0) or 0)
    wallets = len(g.get("wallets") or [])
    buy_usd = float(g.get("buy_usd", 0) or 0)
    v = x.get("vol_changes") or {}
    v1, v2 = v.get("1d"), v.get("2d")
    ch24 = x.get("ch24")
    ch24 = float(ch24) if ch24 is not None else None
    smart = buys > 0 or wallets > 0 or buy_usd > 0
    fresh_volume = (v1 is not None and float(v1) > 0) or (v2 is not None and float(v2) > 0)
    if smart and ch24 is not None and ch24 <= 8 and fresh_volume:
        return "ردپای خرید فعلی + حرکت اولیه"
    if smart:
        return "ردپای خرید فعلی؛ نیازمند بررسی قیمت"
    if fresh_volume and ch24 is not None and ch24 <= 8:
        return "افزایش حجم؛ خرید ولت تأیید نشده"
    return "فقط زیر نظر"


def format_pct(value):
    return "نامشخص" if value is None else f"{float(value):+.2f}%"


def format_coin(x):
    v = x.get("vol_changes") or {}
    components = x.get("pre_pump_components") or {}
    g = x.get("gmgn") or {}
    wallet_available = bool(x.get("wallet_evidence_available"))
    score = x.get("pre_pump_score")
    score_text = "نامشخص" if score is None else f"{float(score):.1f}/100"
    state_labels = {
        "PRE_PUMP_STRONG": "نامزد قوی اولیه",
        "PRE_PUMP_WATCH": "نامزد اولیه؛ زیر نظر",
        "LATE_MOVE": "حرکت انجام شده؛ دیرهنگام",
        "INSUFFICIENT_DATA": "داده ناکافی",
        "WATCH": "فقط زیر نظر",
    }
    state = str(x.get("pre_pump_state") or "UNAVAILABLE")
    current_wallet_evidence = (
        f"{len(g.get('wallets') or [])} ولت / {int(g.get('buy_count', 0) or 0)} خرید / "
        f"{float(g.get('buy_usd', 0) or 0):,.0f} دلار"
        if g else "داده خرید منطبق از GMGN موجود نیست"
    )
    coverage = x.get("pre_pump_coverage_pct")
    coverage_text = "نامشخص" if coverage is None else f"{float(coverage):.0f}%"
    reasons = x.get("reasons") or []
    return (
        f"🔹 {x.get('name', x.get('symbol', 'ارز نامشخص'))} ({x.get('symbol', '?')}) | رتبه #{x.get('rank', '—')}\n"
        f"وضعیت: {candidate_status(x)}\n"
        f"قیمت فیوچرز: ۲۴ساعت {format_pct(x.get('ch24'))} | ۷روز {format_pct(x.get('ch7'))}\n"
        f"امتیاز الگوریتم: {score_text} | {state_labels.get(state, state)}\n"
        f"پوشش اجزای امتیاز: {coverage_text} (نه درصد کامل‌بودن داده‌ها)\n"
        f"اجزای امتیاز: ولت {components.get('wallet', 0):.1f}/30 | حجم {components.get('volume_flow', 0):.1f}/25 | مشتقه {components.get('futures', 0):.1f}/20\n"
        f"موقعیت قیمت/حجم {components.get('accumulation', 0):.1f}/15 | بنیاد {components.get('fundamentals', 0):.1f}/10\n"
        f"حجم فیوچرز: ۲۴ساعت {format_pct(v.get('1d'))} | ۲روز {format_pct(v.get('2d'))} | ۳روز {format_pct(v.get('3d'))} | ۷روز {format_pct(v.get('7d'))} | ۱۴روز {format_pct(v.get('14d'))}\n"
        f"خرید فعلی GMGN: {current_wallet_evidence}\n"
        f"ولت فعال یکتا: {_report_count(x, 'wallet_unique_active_count', wallet_available)} | مشترک فعال: {_report_count(x, 'wallet_unique_shared_count', wallet_available)} | معتبر فعال: {_report_count(x, 'wallet_unique_proven_count', wallet_available)}\n"
        f"سابقه بلندمدت معتبر: {_report_count(x, 'wallet_longterm_proven_count', wallet_available)} (سابقه است، نه اثبات خرید فعلی)\n"
        f"فشار خروج: {_report_number(x.get('wallet_exit_pressure') if wallet_available else None, '%')} | وضعیت کالیبراسیون: {x.get('wallet_calibration_status', 'نامشخص')}\n"
        f"دلیل‌های اصلی: {', '.join(str(r) for r in reasons[:3]) if reasons else 'ثبت نشده'}\n"
        "یادآوری: امتیاز الگوریتم درصد احتمال سود یا تضمین پامپ نیست.\n"
    )


def split_telegram_message(message, limit=3900):
    """Keep paragraph/candidate blocks intact; split oversized blocks by lines."""
    message = str(message)
    paragraphs = message.split("\n\n")
    chunks, current = [], ""
    for index, paragraph in enumerate(paragraphs):
        block = paragraph + ("\n\n" if index < len(paragraphs) - 1 else "")
        if len(block) <= limit:
            if current and len(current) + len(block) > limit:
                chunks.append(current)
                current = ""
            current += block
            continue
        if current:
            chunks.append(current)
            current = ""
        for line in block.splitlines(keepends=True):
            while len(line) > limit:
                if current:
                    chunks.append(current)
                    current = ""
                chunks.append(line[:limit])
                line = line[limit:]
            if current and len(current) + len(line) > limit:
                chunks.append(current)
                current = ""
            current += line
    if current:
        chunks.append(current)
    return chunks or [""]


def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram secrets not configured; skipping Telegram.")
        return
    try:
        from zoneinfo import ZoneInfo
        local_now = datetime.now(ZoneInfo(os.environ.get("BOT_TIMEZONE", "Asia/Tehran")))
        if 3 <= local_now.hour < 10:
            print(f"Telegram quiet hours active ({local_now:%H:%M}); skipping Telegram.")
            return
    except Exception as e:
        print(f"Telegram quiet-hours timezone warning: {e}")
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    for chunk in split_telegram_message(text):
        r = session.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": chunk}, timeout=30)
        r.raise_for_status()


# Telegram interactive control panel
RANK_RANGES = {
    "top100": (1, 100),
    "101_200": (101, 200),
    "201_300": (201, 300),
    "all": (1, 300),
}

def telegram_menu_keyboard():
    return {
        "inline_keyboard": [
            [
                {"text": "⚡ اسکن لحظه‌ای", "callback_data": "run|all|all"},
                {"text": "🔥 فیل کامل", "callback_data": "run|all|all"},
            ],
            [
                {"text": "🥇 رتبه 1–100", "callback_data": "rank|top100|all"},
                {"text": "🥈 رتبه 101–200", "callback_data": "rank|101_200|all"},
            ],
            [
                {"text": "🥉 رتبه 201–300", "callback_data": "rank|201_300|all"},
                {"text": "🐋 اسکن ولت‌محور", "callback_data": "rank|all|all"},
            ],
            [
                {"text": "📊 حجم", "callback_data": "filter|all|volume"},
                {"text": "🐋 Smart Money", "callback_data": "filter|all|smart"},
            ],
            [
                {"text": "🐳 نهنگ", "callback_data": "filter|all|whale"},
                {"text": "👛 ولت‌ها", "callback_data": "filter|all|wallet"},
            ],
        ]
    }


def send_telegram_menu(chat_id=None):
    if not TELEGRAM_BOT_TOKEN:
        return
    target = chat_id or TELEGRAM_CHAT_ID
    if not target:
        return
    try:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        r = session.post(
            url,
            data={
                "chat_id": target,
                "text": "🐋 فیل قبل از پامپ\n\nنوع بررسی را انتخاب کن:",
                "reply_markup": json.dumps(telegram_menu_keyboard(), ensure_ascii=False),
            },
            timeout=30,
        )
        r.raise_for_status()
    except requests.RequestException as e:
        print(f"Telegram menu warning: {e}")


def apply_bot_filters(results):
    """Apply Telegram rank/filter selections without weakening the core scanner."""
    rank_key = os.environ.get("BOT_RANK_RANGE", "all")
    filter_key = os.environ.get("BOT_FILTER", "all")
    selected_filters = [x for x in filter_key.split(",") if x and x != "all"]
    lo, hi = RANK_RANGES.get(rank_key, RANK_RANGES["all"])

    selected = [
        x for x in results
        if x.get("rank") is not None and lo <= int(x["rank"]) <= hi
    ]
    if not selected_filters:
        return selected

    def smart(x):
        g = x.get("gmgn") or {}
        w = x.get("wallet") or {}
        buy_usd = float(g.get("buy_usd", 0) or 0)
        buys = int(g.get("buy_count", 0) or 0)
        wallets = len(g.get("wallets") or [])
        ratio = w.get("buy_sell_ratio_7d")
        buyers = int(w.get("buyers_7d", 0) or 0)
        sellers = int(w.get("sellers_7d", 0) or 0)
        return (
            buy_usd >= 2500
            or buys >= 2
            or wallets >= 2
            or int(x.get("radar_active_wallet_count", 0) or 0) >= 1
            or int(x.get("radar_proven_holding_wallet_count", 0) or 0) >= 1
            or (ratio is not None and ratio > 1.10 and buyers > sellers)
        )

    def whale(x):
        g = x.get("gmgn") or {}
        return (
            float(g.get("buy_usd", 0) or 0) >= 10000
            or float(g.get("largest_buy_usd", 0) or 0) >= 10000
        )

    def wallet(x):
        return (
            bool(x.get("wallet"))
            or int(x.get("wallet_overlap", 0) or 0) >= 1
            or int(x.get("smart_wallet_overlap", 0) or 0) >= 1
            or int(x.get("wallet_accumulation", 0) or 0) >= 1
            or int(x.get("radar_active_wallet_count", 0) or 0) >= 1
            or int(x.get("radar_proven_holding_wallet_count", 0) or 0) >= 1
        )

    def volume(x):
        v = x.get("vol_changes") or {}
        v1, v2 = v.get("1d"), v.get("2d")
        return (v1 is not None and v1 > 0) or (v2 is not None and v2 > 0)

    def technical(x):
        tech = x.get("tech") or {}
        for tf in ("5m", "15m", "1h", "4h", "1d"):
            t = tech.get(tf) or {}
            if not t:
                continue
            close, vwap = t.get("close"), t.get("vwap")
            bullish = 0
            if t.get("rsi") is not None and 45 <= float(t["rsi"]) <= 70:
                bullish += 1
            if t.get("ema5") is not None and t.get("ema13") is not None and t["ema5"] > t["ema13"]:
                bullish += 1
            if t.get("macd_bull_cross") or (
                t.get("macd") is not None and t.get("macd_signal") is not None and t["macd"] > t["macd_signal"]
            ):
                bullish += 1
            if close is not None and vwap is not None and close >= vwap:
                bullish += 1
            if t.get("volume_ratio") is not None and t["volume_ratio"] >= 1.20:
                bullish += 1
            if t.get("ichimoku_tenkan") is not None and t.get("ichimoku_kijun") is not None and t["ichimoku_tenkan"] > t["ichimoku_kijun"]:
                bullish += 1
            if bullish >= 2:
                return True
        return False

    checks = {
        "smart": smart,
        "whale": whale,
        "wallet": wallet,
        "volume": volume,
        "technical": technical,
    }
    return [x for x in selected if all(checks[key](x) for key in selected_filters if key in checks)]


def main():
    print("🐋 FIL BEFORE PUMP — EARLY SCANNER")
    coins = [x for x in get_market() if x.get("cmc_rank") is not None and int(x.get("cmc_rank")) <= 300]
    history = load_history()
    now_ts = int(datetime.now(timezone.utc).timestamp())

    # Futures are the primary volume source; CMC is metadata only.
    binance_futures = load_binance_futures_symbols()
    _, bybit_linear = load_bybit_symbols()
    gate_futures = load_gate_futures_symbols()
    futures_universe = binance_futures | bybit_linear | gate_futures
    ftickers = futures_tickers()
    fhistory = load_futures_history()

    eligible_pairs = []
    for coin in coins:
        symbol = str(coin.get("symbol") or "").upper()
        pair = f"{symbol}USDT"
        if symbol and is_primary_crypto_asset(coin) and pair in futures_universe and pair in ftickers and ftickers[pair]["volume"] > 0:
            eligible_pairs.append(pair)

    # Backfill history on the SAME exchange selected by the live ticker.
    preferred_sources = {
        pair: ftickers[pair]["source"]
        for pair in eligible_pairs
        if pair in ftickers
    }
    futures_daily_backfill(eligible_pairs, fhistory, preferred_sources)
    save_futures_history(fhistory)

    results = []
    for coin in coins:
        q = coin.get("quote", {}).get("USD", {})
        symbol = coin.get("symbol", "")
        pair = f"{str(symbol).upper()}USDT"
        ticker = ftickers.get(pair)
        if not symbol or not ticker or ticker["volume"] <= 0:
            continue
        if not is_primary_crypto_asset(coin) or pair not in futures_universe:
            continue

        changes = futures_volume_signals(
            pair,
            ticker["volume"],
            fhistory,
            ticker.get("source"),
        )
        available = [v for v in changes.values() if v is not None]
        early = any(v > 0 for v in available)
        strong = any(v >= 3 for v in available)
        acceleration = any(v >= 10 for v in available)
        vol_info = (changes, early, strong, acceleration, max([v for v in available if v > 0], default=0.0))

        coin_for_score = dict(coin)
        coin_for_score["quote"] = dict(coin["quote"])
        coin_for_score["quote"]["USD"] = dict(q)
        coin_for_score["quote"]["USD"]["volume_24h"] = ticker["volume"]
        futures_change7 = futures_price_change(
            pair, ticker.get("price"), fhistory, ticker.get("source"), days=7
        )
        coin_for_score["quote"]["USD"]["percent_change_1h"] = None
        coin_for_score["quote"]["USD"]["percent_change_24h"] = ticker.get("change24")
        coin_for_score["quote"]["USD"]["percent_change_7d"] = futures_change7
        coin_for_score["quote"]["USD"]["percent_change_30d"] = None
        if not available:
            score, reasons, stage = 1.0, ["futures contract", "futures volume history pending"], "WATCH"
        else:
            score, reasons, stage = score_coin(coin_for_score, vol_info, {})

        results.append({
            "name": coin.get("name", symbol),
            "symbol": symbol,
            "rank": coin.get("cmc_rank"),
            "score": score,
            "reasons": reasons,
            "stage": stage,
            "price_usd": float(ticker.get("price") or q.get("price") or 0),
            "futures_change24": float(ticker.get("change24") or 0),
            "futures_exchange_count": len(ticker.get("exchange_sources") or []),
            "coin_metadata": {
                "circulating_supply": coin.get("circulating_supply"),
                "total_supply": coin.get("total_supply"),
                "max_supply": coin.get("max_supply"),
            },
            "vol_changes": changes,
            "current_volume": ticker["volume"],
            "tech": {},
            "quote": q,
            "futures_source": ticker.get("source"),
            "futures_contract": pair,
            "ch1": None,
            "ch24": float(ticker.get("change24") or 0),
            "ch7": futures_change7,
        })

    # ================================================================
    # FIL COMPLETE PIPELINE
    # GMGN Smart Money -> volume -> wallet/whale -> technical.
    # Strong early Smart Money candidates are retained even when a
    # technical layer is weak or temporarily unavailable.
    # ================================================================

    results.sort(key=lambda x: (
        x["score"],
        x["vol_changes"].get("1d") or -999999,
        x["vol_changes"].get("3d") or -999999,
    ), reverse=True)

    enrich_futures_derivatives(results, ftickers)
    requested_filters = [x for x in os.environ.get("BOT_FILTER", "all").split(",") if x and x != "all"]

    # Layer 1: GMGN Smart Money FIRST.
    gmgn = gmgn_enrichment()
    if gmgn:
        for result in results:
            apply_gmgn_signals(result, gmgn.get(str(result["symbol"]).upper()))
            signal = gmgn.get(str(result["symbol"]).upper()) or {}
            shared_wallets = signal.get("common_wallets") or []
            result["shared_wallet_count"] = int(signal.get("common_wallet_count", len(shared_wallets)) or 0)
            result["shared_wallets"] = shared_wallets
            result["shared_wallet_assets"] = signal.get("common_assets") or []
            if result["shared_wallet_count"] >= 1:
                result["score"] = round(result["score"] + min(12, 3 * result["shared_wallet_count"]), 1)
                result["reasons"].append(f"GMGN shared wallets: {result['shared_wallet_count']}")
    results.sort(key=lambda x: (
        1 if x.get("gmgn") else 0,
        (x.get("gmgn") or {}).get("score", 0) or 0,
        x["score"],
        x["vol_changes"].get("1d") or -999999,
    ), reverse=True)

    # Layer 2: wallet / whale. Additive only; no wallet signal is a hard exclusion.
    wallet_layers = []
    if (SOLSCAN_API_KEY or GOLDRUSH_API_KEY) and results:
        coin_by_symbol = {str(c.get("symbol") or "").upper(): c for c in coins}
        wallet_filters_requested = any(x in requested_filters for x in ("wallet", "smart", "whale"))
        wallet_scan_limit = len(results) if wallet_filters_requested else min(300, len(results))
        for result in results[:wallet_scan_limit]:
            coin = coin_by_symbol.get(str(result["symbol"]).upper())
            layers = []
            if SOLSCAN_API_KEY:
                layer = solscan_wallet_layer(result["symbol"])
                if layer:
                    layers.append(layer)
            if coin:
                # Exact chain+contract GMGN flow is independent of holder-map
                # availability. Symbol-only history is deliberately excluded.
                flow_layer = gmgn_flow_for_coin(coin)
                if flow_layer:
                    layers.append(flow_layer)
            if GOLDRUSH_API_KEY and coin:
                layer = goldrush_wallet_layer(coin)
                if layer:
                    layers.append(layer)
            for layer in layers:
                layer["price_usd"] = float(result.get("price_usd") or 0)
                if layer.get("holders"):
                    wallet_layers.append(layer)
                apply_wallet_signals(result, layer)
            if layers:
                result["wallet_provider"] = ",".join(sorted({l.get("provider", l.get("chain", "onchain")) for l in layers}))
            # A returned adapter object is not automatically project coverage:
            # the confluence layer requires at least one non-zero project metric.
            # Keep the coverage reason aligned with that exact evidence rule.
            result["project_layer_missing_reason"] = project_layer_reason_for_layers(coin, layers)
            time.sleep(0.10)

        wallet_history = update_wallet_history(wallet_layers)
        for result in results:
            result["wallet_overlap"] = wallet_overlap(wallet_history, result["symbol"])
            if result["wallet_overlap"] >= 1:
                result["score"] = round(result["score"] + min(10, 4 * result["wallet_overlap"]), 1)
                result["reasons"].append(f"همپوشانی ولت: {result['wallet_overlap']}")

    # $5K Wallet Radar: active capital + proven pre-pump history + shared wallets.
    # This is additive/read-only; exits never become an automatic hard rejection.
    wallet_radar = load_wallet_radar()
    for result in results:
        apply_wallet_radar_signals(result, wallet_radar)

    # Cross-wallet clustering: active shared wallets are additive and read-only.
    wallet_clusters = load_wallet_clusters()
    for result in results:
        apply_wallet_cluster_signals(result, wallet_clusters)

    # Unified wallet conviction: deduplicate the same wallet across GMGN, Quality, Radar and Clustering.
    # Long-term signal-wallet profiles and the bounded paper calibration memory
    # join the same deduplicated pool, so wallet history now reaches the gate.
    signal_profiles = load_signal_profiles()
    profile_index = build_profile_index(signal_profiles)
    performance_memory = load_performance_memory()
    for result in results:
        profile_rows = rows_for_symbol(
            result.get("symbol"),
            profile_index.get(str(result.get("symbol") or "").upper()),
        )
        wallet_conviction_signals(result, profile_rows, performance_memory)

    # Final wallet-first confluence: no duplicate wallet scoring and no technical gate.
    btc_ticker = ftickers.get("BTCUSDT") or {}
    eth_ticker = ftickers.get("ETHUSDT") or {}
    market_context = {
        "btc24": float(btc_ticker.get("change24") or 0),
        "eth24": float(eth_ticker.get("change24") or 0),
        "btc7": futures_price_change("BTCUSDT", btc_ticker.get("price"), fhistory, btc_ticker.get("source"), days=7) or 0,
        "eth7": futures_price_change("ETHUSDT", eth_ticker.get("price"), fhistory, eth_ticker.get("source"), days=7) or 0,
    }
    for result in results:
        build_confluence(result, market_context)
        score_pre_pump_candidate(result)
        result["reasons"].append(f"Fil Confluence: {result['fil_confluence_score']:.1f}/100")
        result["reasons"].append(f"Pre-Pump Intelligence: {result['pre_pump_score']:.1f}/100 ({result['pre_pump_state']})")

    # لایه تکنیکال در این نسخه اجرا نمی‌شود؛ فیلتر اصلی ولت‌محور است.
    save_history(history)

    # Fresh-volume guard: 2d is the main 48h inflow check. A strong 1d
    # rebound cannot by itself rescue a severe 2d contraction. Meaningful
    # Smart Money/Whale evidence may override this guard; wallet-overlap
    # history alone does not.
    MAX_RECOVERY_2D_DROP = -15.0

    def meaningful_smart_money(result):
        g = result.get("gmgn") or {}
        buy_usd = float(g.get("buy_usd", 0) or 0)
        buys = int(g.get("buy_count", 0) or 0)
        wallets = len(g.get("wallets") or [])
        shared_wallets = int(result.get("shared_wallet_count", 0) or 0)
        if buy_usd >= 2500:
            return True
        if buys >= 2 and wallets >= 2:
            return True
        if shared_wallets >= 1:
            return True
        if int(g.get("proven_wallet_count", 0) or 0) > 0 and float(result.get("ch24") or 0) <= 8 and float(result.get("ch7") or 0) <= 20:
            return True

        # Long-term wallet history is priority 3 of the signal priority, so a
        # proven long-term record protects a candidate here exactly like a
        # proven GMGN wallet does.
        if meaningful_wallet_intel(result):
            return True

        w = result.get("wallet") or {}
        ratio = w.get("buy_sell_ratio_7d")
        buyers = int(w.get("buyers_7d", 0) or 0)
        sellers = int(w.get("sellers_7d", 0) or 0)
        return buyers > sellers and (ratio is None or ratio > 1.10)

    before_guard = len(results)
    filtered_results = []
    for result in results:
        v = result.get("vol_changes") or {}
        v1 = v.get("1d")
        v2 = v.get("2d")
        override = meaningful_smart_money(result)

        # Keep assets with fresh 24-48h inflow. Keep a mild 2d recovery
        # (down to -15%) when 1d is strongly positive. Severe 2d weakness
        # is removed unless there is meaningful Smart Money/Whale evidence.
        if v2 is not None and v2 <= MAX_RECOVERY_2D_DROP and not override:
            result["reasons"].append("حذف: افت حجم ۲روزه بیشتر از ۱۵٪")
            continue
        if (
            v2 is not None and v2 < 0 and v2 > MAX_RECOVERY_2D_DROP
            and (v1 is None or v1 <= 5)
        ):
            result["reasons"].append("تحت نظر: بازیابی ضعیف حجم ۱روزه")
        filtered_results.append(result)

    results = filtered_results
    removed = before_guard - len(results)
    if removed:
        print(f"Fresh-volume guard removed {removed} severe 2d-volume contraction candidates.")

    # CoinGlass execution is disabled in this wallet-first build; no API call is required here.\n\n    # Final wallet-first ordering: wallet accumulation/recurring activity and
    # Smart Money evidence lead the candidate list. Volume remains an important
    # supporting signal, but technical strength is intentionally not used here.
    results.sort(key=lambda x: (
        float(x.get("pre_pump_score", 0) or 0),
        float(x.get("pre_pump_coverage_pct", 0) or 0),
        float(x.get("fil_confluence_score", 0) or 0),
        float(x.get("wallet_conviction_score", 0) or 0),
        int(x.get("wallet_unique_proven_count", 0) or 0),
        int(x.get("wallet_longterm_proven_count", 0) or 0),
        int(x.get("wallet_unique_shared_count", 0) or 0),
        int(x.get("wallet_unique_active_count", 0) or 0),
        int(x.get("radar_proven_holding_wallet_count", 0) or 0),
        int(x.get("cluster_proven_holding_wallet_count", 0) or 0),
        int(x.get("wallet_accumulation", 0) or 0),
        int(x.get("smart_wallet_overlap", 0) or 0),
        1 if x.get("wallet") else 0,
        (x.get("gmgn") or {}).get("score", 0) or 0,
        int((x.get("gmgn") or {}).get("buy_count", 0) or 0),
        float((x.get("gmgn") or {}).get("buy_usd", 0) or 0),
        x["score"],
        x["vol_changes"].get("1d") or -999999,
    ), reverse=True)

    # Apply the selection made from the Telegram control panel.
    results = apply_bot_filters(results)

    # Build the next-stage paper-trading plan automatically. This remains
    # strictly read-only: no exchange order or API credential is used.
    trade_readiness = build_trade_readiness(results)
    raw_plans = trade_readiness.get("plans", [])
    approved_plans = filter_risk_plans(raw_plans)
    rejected_plans = []
    for plan in raw_plans:
        decision = evaluate_risk(plan)
        if not decision["approved"]:
            rejected_plans.append({
                "symbol": plan.get("symbol"),
                "state": plan.get("state"),
                "blockers": decision["blockers"],
                "mode": decision["mode"],
            })
    trade_readiness["risk_gate"] = {
        "mode": "PAPER_ONLY",
        "orders_enabled": False,
        "input_plan_count": len(raw_plans),
        "approved_plan_count": len(approved_plans),
        "rejected_plan_count": len(rejected_plans),
        "rejected_plans": rejected_plans[:50],
    }
    trade_readiness["plans_before_risk_gate"] = raw_plans[:50]
    trade_readiness["plans"] = approved_plans
    trade_readiness["paper_ready_count"] = len(approved_plans)
    print(
        f"Trade readiness: {len(raw_plans)} candidates | "
        f"{len(approved_plans)} risk-approved | "
        f"{len(rejected_plans)} risk-rejected"
    )

    # Paper-book mutation is fail-closed for every workflow. It requires explicit
    # opt-in, a released kill switch, and a fresh futures quote for each entry.
    paper_enabled = paper_trading_is_enabled()
    if paper_enabled:
        open_positions = open_positions_for_monitoring()
        paper_prices = build_paper_position_price_map(ftickers, open_positions)
        stop_candles = {}
        for position in open_positions:
            symbol = str(position.get("symbol") or "").upper()
            source = str(position.get("source") or "")
            if symbol:
                cursor = int(position.get("last_stop_check_candle_ts") or 0)
                if cursor:
                    start_ms = cursor + 60000
                else:
                    # A zero cursor is a real recovery case, not "fetch latest":
                    # seed the first complete candle after this position entered.
                    try:
                        entry_dt = datetime.fromisoformat(
                            str(position.get("entry_time") or "").replace("Z", "+00:00")
                        )
                        if entry_dt.tzinfo is None:
                            raise ValueError("entry_time must be timezone-aware")
                        entry_ms = int(entry_dt.timestamp() * 1000)
                        start_ms = (entry_ms // 60000 + 1) * 60000
                    except (TypeError, ValueError, OverflowError):
                        start_ms = None
                stop_candles[symbol] = fetch_stop_candles(symbol, source, start_ms)
        paper_state = update_paper_trading(
            approved_plans,
            current_prices=paper_prices,
            stop_candles=stop_candles,
            enabled=True,
        )
        print(
            f"Paper trading: {paper_state.get('summary', {}).get('open_count', 0)} open | "
            f"{paper_state.get('summary', {}).get('closed_count', 0)} closed | "
            f"{paper_state.get('summary', {}).get('win_count', 0)} wins"
        )
    else:
        paper_state = {"summary": {}}
        print("Paper trading update disabled; paper_trades.json remains untouched.")

    btc_ticker = ftickers.get("BTCUSDT") or {}
    eth_ticker = ftickers.get("ETHUSDT") or {}
    btc24 = btc_ticker.get("change24")
    eth24 = eth_ticker.get("change24")
    btc7 = futures_price_change("BTCUSDT", btc_ticker.get("price"), fhistory, btc_ticker.get("source"), days=7)
    eth7 = futures_price_change("ETHUSDT", eth_ticker.get("price"), fhistory, eth_ticker.get("source"), days=7)
    market_regime_text = (
        f"بازار BTC/ETH فیوچرز: BTC ۲۴ساعت {format_pct(btc24)} / ۷روز {format_pct(btc7)} | "
        f"ETH ۲۴ساعت {format_pct(eth24)} / ۷روز {format_pct(eth7)}\n"
    )

    total_accum = sum(int(x.get("wallet_accumulation", 0) or 0) for x in results)
    total_reducing = sum(int(x.get("wallet_reductions", 0) or 0) for x in results)
    recurring_wallet_ids = set()
    shared_wallet_ids = set()
    proven_wallet_ids = set()
    for item in results:
        wallet_layer = item.get("wallet") or {}
        for rw in wallet_layer.get("recurring_wallets", []) or []:
            if rw.get("wallet"):
                recurring_wallet_ids.add(str(rw["wallet"]))
        for sw in item.get("shared_wallets", []) or []:
            if sw.get("wallet"):
                shared_wallet_ids.add(str(sw["wallet"]))
        gm = item.get("gmgn") or {}
        for pw in gm.get("proven_wallets", []) or []:
            if pw.get("wallet"):
                proven_wallet_ids.add(str(pw["wallet"]))
    wallet_summary_text = (
        f"👛 خلاصه ولت‌ها: انباشت ثبت‌شده {total_accum} | "
        f"ولت‌های پرتکرار {len(recurring_wallet_ids)} | "
        f"ولت‌های مشترک {len(shared_wallet_ids)} | "
        f"کاهش موجودی {total_reducing} | "
        f"ولت‌های دارای سابقه موفق {len(proven_wallet_ids)}\n"
        "توجه: سابقه موفق ولت با خرید فعلی آن یکی نیست.\n"
    )

    header = (
        "🐋 فیل کامل قبل از پامپ — کاندیداهای اولیه\n\n"
        + wallet_summary_text
        + market_regime_text
        + "بازار فیوچرز/پرپچوال: Binance + Bybit + Gate\n"
        "اولویت: 🐋 Smart Money → 👛 ولت مشترک → سابقه ولت → وضعیت خروج → 🐳 نهنگ → 💰 حجم\n"
        "لایه‌های پشتیبان: GMGN + Solscan + GoldRush + حجم فیوچرز + BTC/ETH\n"
        "امتیاز الگوریتم: کیف‌پول ۳۰ + جریان حجم ۲۵ + مشتقه ۲۰ + موقعیت قیمت/حجم ۱۵ + بنیاد ۱۰.\n"
        "موقعیت قیمت/حجم، معیار انباشت کیف‌پول نیست؛ پوشش اجزا نیز درصد کامل‌بودن داده‌ها نیست.\n"
        "تکنیکال از این نسخه حذف شده تا سیگنال‌ها شلوغ نشوند.\n"
        "منبع حجم: فیوچرز زنده + تاریخچه روزانه فیوچرز\n"
        "نمایش حجم: ۲۴ساعت / ۲روز / ۳روز / ۷روز / ۱۴روز\n"
        "فیلتر حجم: ۱روز/۲روز معیار اصلی؛ ۳روز فقط زمینه است و حذف قطعی نمی‌کند.\n"
        "Fallback: Gate Futures در صورت محدودیت Binance/Bybit\n"
        "پامپ قبلی قیمت شرط نیست.\n"
        "🐋 وضعیت ولت: 🟢 نگهداری محتمل | 🟡 فروش جزئی | 🔴 خروج/توزیع | ⚪ نامشخص\n"
        "🐋 منابع آن‌چین: Solscan + GoldRush\n"
        "⚠️ انتقال خام هیچ‌وقت خرید/فروش محسوب نمی‌شود؛ برای این سیگنال باید جریان معامله توسط ارائه‌دهنده برچسب‌گذاری شده باشد.\n"
        "⚠️ استیبل‌کوین‌ها، سهام توکنیزه و دارایی‌های طلاپشتوانه حذف می‌شوند.\n\n"
    )
    follow_candidates = [
        x for x in results
        if (
            int((x.get("gmgn") or {}).get("proven_wallet_count", 0) or 0) > 0
            or int(x.get("radar_proven_holding_wallet_count", 0) or 0) > 0
        )
    ]
    follow_lines = ["🐋 کیف‌پول‌های موفق و ورودهای فعلی — فقط شواهد قابل‌اثبات"]
    if follow_candidates:
        for x in follow_candidates[:10]:
            g = x.get("gmgn") or {}
            proven_wallets = list(g.get("proven_wallets") or [])
            known_wallet_ids = {str(row.get("wallet") or "").lower() for row in proven_wallets}
            for row in x.get("radar_proven_wallets") or []:
                wallet_id = str(row.get("wallet") or "").lower()
                if wallet_id and wallet_id not in known_wallet_ids:
                    proven_wallets.append(row)
                    known_wallet_ids.add(wallet_id)
            follow_lines.append(
                f"🔹 {x.get('name', x.get('symbol', '?'))} ({x.get('symbol', '?')}) #{x.get('rank', '—')} | "
                f"فیوچرز ۲۴ساعت {format_pct(x.get('ch24'))} | ۷روز {format_pct(x.get('ch7'))}"
            )
            follow_lines.append(
                f"خرید فعلی از ولت اثبات‌شده: {len(proven_wallets)} | "
                f"سابقه موفق GMGN: {g.get('reputation_wins', 0)}/{g.get('reputation_attempts', 0)} | "
                f"رادار فعال: {x.get('radar_active_wallet_count', 0)} | "
                f"رادار معتبر: {x.get('radar_proven_holding_wallet_count', 0)} | "
                f"ولت مشترک فعال: {x.get('radar_shared_holding_wallet_count', 0)}"
            )
            for profile in proven_wallets[:3]:
                wallet = str(profile.get('wallet') or '')
                short = wallet[:8] + '…' + wallet[-6:] if len(wallet) > 18 else wallet or 'نامشخص'
                examples = profile.get('recent_examples') or []
                example = examples[0] if examples else {}
                entry_ts = int(example.get('timestamp') or example.get('entry_timestamp') or 0)
                entry_time = datetime.fromtimestamp(entry_ts, timezone.utc).strftime('%Y-%m-%d %H:%M UTC') if entry_ts else 'زمان ورود تاریخی: نامشخص'
                multiple = example.get('peak_multiple') or example.get('multiple')
                growth = f"{(float(multiple) - 1.0) * 100:+.1f}%" if multiple is not None else 'نامشخص'
                attempts = profile.get('observed_opportunities')
                win_rate = profile.get('pre_pump_win_rate')
                successes = profile.get('successful_pre_pump_entries')
                if successes is None and attempts is not None and win_rate is not None:
                    successes = round(int(attempts) * float(win_rate) / 100.0)
                if successes is None:
                    successes = 'نامشخص'
                attempts = attempts if attempts is not None else 'نامشخص'
                hold_count = profile.get('entries_holding')
                state_labels = {'holding': 'نگهداری', 'trimmed': 'فروش جزئی', 'holding_unknown_balance': 'نگهداری؛ موجودی نامشخص', 'exited': 'خروج'}
                wallet_state = state_labels.get(profile.get('state')) or ('سوابق بدون خروج ثبت‌شده: ' + str(hold_count) if hold_count is not None else 'وضعیت فعلی نامشخص')
                follow_lines.append(
                    f"👛 {short} | موفق: {successes}/{attempts} ({format_pct(win_rate)}) | "
                    f"{entry_time} | رشد اوج تاریخی: {growth} | وضعیت: {wallet_state}"
                )
    else:
        follow_lines.append("در این اسکن خرید فعلیِ کیف‌پول اثبات‌شده تأیید نشده است؛ سابقه تاریخی به‌تنهایی سیگنال ورود نیست.")
    message = header + "\n".join(follow_lines) + "\n\n" + (
        '\n\n'.join(format_coin(x).rstrip() for x in results[:30]) + '\n'
        if results else 'در این اسکن نامزد دارای افزایش حجم و داده کافی ثبت نشد.'
    )

    # گزارش ولت‌های مشترک در انتهای هر گزارش ۳۰ دقیقه‌ای.
    common_rows = (gmgn.get('__COMMON_WALLETS__') or []) if gmgn else []
    common_states = (gmgn.get('__COMMON_WALLET_STATES__') or {}) if gmgn else {}
    candidate_symbols = {str(x.get('symbol') or '').upper() for x in results}
    common_rows = [x for x in common_rows if any(a in candidate_symbols for a in x.get('assets', []))]
    common_rows.sort(key=lambda x: (len([a for a in x.get('assets', []) if a in candidate_symbols]), x.get('asset_count', 0)), reverse=True)
    common_lines = ['', '🔗 ولت‌های مشترک — گزارش هر ۳۰ دقیقه', 'فقط ولت‌هایی که روی حداقل ۲ ارز خرید داشته‌اند:']
    if common_rows:
        for item in common_rows[:15]:
            wallet = item.get('wallet', '')
            short = wallet[:8] + '…' + wallet[-6:] if len(wallet) > 18 else wallet
            assets = item.get('assets') or []
            candidate_assets = [a for a in assets if a in candidate_symbols]
            states = []
            for asset in candidate_assets:
                for row in common_states.get(asset, []):
                    if row.get('wallet') == wallet:
                        states.append(row.get('status'))
            common_lines.append(
                f"👛 {short} | ارزها: {', '.join(assets[:10])} | "
                f"🟢 {states.count('🟢 خرید و نگهداری محتمل')} | "
                f"🟡 {states.count('🟡 فروش جزئی')} | "
                f"🔴 {states.count('🔴 خروج/توزیع')}"
            )
    else:
        common_lines.append('اطلاعات کافی برای ولت مشترک در این اسکن وجود ندارد.')
    message += '\n' + '\n'.join(common_lines)
    print(message)
    send_telegram(message)
    # The control panel is opened with /start; do not send unsolicited menu messages.

if __name__ == "__main__":
    main()