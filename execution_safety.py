"""Fail-closed execution controls shared by scanner and simulators.

Live execution is intentionally unavailable until a separately reviewed
exchange adapter and live-order test suite exist.
"""
from __future__ import annotations

import os

LIVE_EXECUTION_IMPLEMENTED = False


def _flag(name: str, default: str = "0") -> bool:
    return str(os.environ.get(name, default)).strip().lower() in {"1", "true", "yes", "on"}


def emergency_stop_active() -> bool:
    # The paper kill switch defaults ON; an operator must deliberately release it.
    return _flag("EMERGENCY_STOP", "0") or _flag("PAPER_TRADING_KILL_SWITCH", "1")


def paper_trading_enabled() -> bool:
    return _flag("PAPER_TRADING_ENABLED", "0") and not emergency_stop_active()


def live_orders_enabled() -> bool:
    # Environment variables alone can never arm live trading in this codebase.
    return LIVE_EXECUTION_IMPLEMENTED and _flag("LIVE_ORDERS_ENABLED", "0") and not _flag("EMERGENCY_STOP", "1")
