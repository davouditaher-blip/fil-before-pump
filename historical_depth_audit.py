#!/usr/bin/env python3
"""Historical Depth Audit.

Read-only measurement of how much history the repository actually holds, and
whether a 180d or 365d reverse-discovery run is supported by data already
present. Observational only: this module changes no threshold, no gate, no
production decision logic, and writes nothing except its own report artifact.

What it answers
    1. Real historical depth per source, at 90d / 180d / 365d / older buckets.
    2. Coverage by chain and by provider/source.
    3. How many assets have 90d / 180d / 365d of observed coverage.
    4. Whether longer historical coverage exists in the committed archive.

How to interpret the buckets
    The production discovery engine has no 90-day minimum asset-history gate:
    it considers assets with at least two valid, contract-identified price
    observations. The 90d / 180d / 365d buckets in this audit are coverage
    measurements only. They describe the width of observed data and must not be
    interpreted as production eligibility or as a reason to discard a candidate.

Reuse, not reimplementation
    Row parsing comes from ``wallet_history_validation`` (``event_ts``,
    ``asset_identity``, ``wallet_index``, ``dedupe``) and asset observation
    construction from ``reverse_historical_discovery`` (``asset_observations``,
    ``asset_history_days``). Depth arithmetic is new but trivial. No historical
    parsing logic is duplicated here, and no writer is added.

Determinism
    Everything except ``generated_at`` is a pure function of the files on disk.
    ``payload_sha256`` is SHA-256 over the report minus ``generated_at`` and minus
    the digest itself, matching the convention already used by
    ``proven_wallet_registry.json`` and ``reverse_historical_discovery.json``.

Usage
    python3 historical_depth_audit.py            # write the report
    python3 historical_depth_audit.py --verify   # rebuild and compare, no write
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import reverse_historical_discovery as rhd
import wallet_history_validation as whv

HERE = Path(__file__).resolve().parent

#: The committed GMGN archive used by Reverse Historical Discovery.
#: Prefer the gzip artifact because the raw JSON is not committed in current main.
PRIMARY_ARCHIVE = HERE / "gmgn_wallet_history.json.gz"
DISCOVERY_ARTIFACT = HERE / "reverse_historical_discovery.json"
REGISTRY = HERE / "proven_wallet_registry.json"

#: Secondary datasets inventoried for depth. Read-only, never written. These are
#: measured to answer "could an existing source supply the missing width?"
#: without adding any provider.
SECONDARY_SOURCES: tuple[dict[str, str], ...] = (
    {"name": "wallet_history.json", "kind": "holdings_snapshot_per_wallet"},
    {"name": "wallet_events.json", "kind": "wallet_activity_events"},
    {"name": "historical_replay.json", "kind": "forward_only_replay_observations"},
    {"name": "futures_volume_history.json", "kind": "exchange_futures_volume_and_price"},
    {"name": "volume_history.json", "kind": "aggregator_volume_and_price"},
)

#: Depth buckets. The gate value is included so the report states which bucket
#: the production gate sits in without this module having to read it from
#: production config.
DEPTH_BUCKETS_DAYS = (90, 180, 365)

SCHEMA_VERSION = 1
MODE = "HISTORICAL_DEPTH_AUDIT_READ_ONLY"

NON_DETERMINISTIC = ("generated_at",)
DAY_SECONDS = 86_400

# Historical depth is still measured in 90/180/365-day buckets, but 90 days
# is no longer a production discovery gate. Keep this comparison window
# explicit and independent from reverse_historical_discovery.MIN_ASSET_HISTORY_DAYS.
AUDIT_COMPARISON_WINDOW_DAYS = 90.0

LIMITATIONS = {
    "observation_time_is_not_market_time": (
        "Depth is measured from wallet_history_validation.event_ts, which "
        "prefers trade_timestamp and falls back to the collector's timestamp. "
        "Rows without trade_timestamp therefore contribute a collection-time "
        "lower bound rather than a true trade time, so measured spans can "
        "understate real depth."
    ),
    "depth_is_observed_price_coverage": (
        "An asset's depth here is the span between its earliest and latest "
        "observed trade prices. Prices exist only where some wallet traded, so "
        "this is observed coverage, not a continuous OHLC series, and an asset "
        "quietly traded twice a week apart reads as a single wide span."
    ),
    "archive_width_bounds_every_widow": (
        "No asset's measured span can exceed the whole archive's span. The "
        "audit measures each asset independently against the 90, 180 and 365 "
        "day coverage buckets; archive-wide span is only an upper bound, not "
        "a substitute for per-asset coverage."
    ),
    "gate_is_per_asset_not_per_archive": (
        "The production gate is applied per asset. Archive-wide depth is "
        "reported alongside it only because it upper-bounds every per-asset "
        "value and is the simplest proof of infeasibility."
    ),
    "secondary_sources_are_not_substitutes": (
        "Volume, price and activity datasets are inventoried for depth but are "
        "not shown to be a drop-in replacement for per-asset wallet trade "
        "history. Where they could plausibly widen coverage that is recorded as "
        "a candidate source only; no provider was added by this audit."
    ),
    "counts_are_observed_not_verified_externally": (
        "Row and wallet counts are as stored on disk. This audit does not "
        "re-query any provider to confirm them."
    ),
}

METHODOLOGY = {
    "event_time": "wallet_history_validation.event_ts (trade_timestamp, else timestamp)",
    "asset_identity": "wallet_history_validation.asset_identity (chain + contract)",
    "price": "wallet_history_validation.event_price (price_usd, else price, else priceUsd)",
    "asset_observations": "reverse_historical_discovery.asset_observations (deduped across all wallets)",
    "asset_span_days": "reverse_historical_discovery.asset_history_days (last_ts - first_ts)",
    "wallet_span_days": "last event_ts - first event_ts, per wallet",
    "read_only": (
        "No dataset, registry, gate or production module is opened for writing. "
        "The only file this module writes is its own report."
    ),
    "gate_untouched": (
        "The audit measures 90/180/365-day observed-history coverage only. "
        "The production discovery minimum is MIN_ASSET_HISTORY_DAYS=0; the "
        "90-day comparison does not reject production discovery candidates."
    ),
}


def file_payload(path: Path) -> bytes:
    """Return the canonical uncompressed archive payload for stable provenance."""
    raw = path.read_bytes()
    return gzip.decompress(raw) if path.suffix == ".gz" else raw


def file_md5(path: Path) -> str:
    return hashlib.md5(file_payload(path)).hexdigest()


def iso(ts: int | float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(int(ts), timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def payload_digest(envelope: Mapping[str, Any]) -> str:
    """SHA-256 over every field that must not change between runs.

    Two exclusions, both required: ``generated_at`` is the wall-clock stamp, and
    ``determinism.payload_sha256`` is the digest itself, which is nested and
    would otherwise be hashed into itself and never verify on reload.
    """
    payload = {k: v for k, v in envelope.items() if k not in NON_DETERMINISTIC}
    determinism = dict(payload.get("determinism") or {})
    determinism.pop("payload_sha256", None)
    payload["determinism"] = determinism
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _percentiles(values: Sequence[float]) -> dict[str, float | None]:
    """Sorted percentile summary. Returns None when there is nothing to measure."""
    if not values:
        return {"p50": None, "p90": None, "p99": None, "max": None, "min": None}
    ordered = sorted(values)
    n = len(ordered)
    return {
        "p50": round(ordered[n // 2], 4),
        "p90": round(ordered[min(n - 1, int(n * 0.9))], 4),
        "p99": round(ordered[min(n - 1, int(n * 0.99))], 4),
        "max": round(ordered[-1], 4),
        "min": round(ordered[0], 4),
    }


def bucket_counts(spans: Sequence[float]) -> dict[str, Any]:
    """Count how many spans reach each depth bucket, plus the >365d case."""
    return {
        "at_least_90d": sum(1 for s in spans if s >= 90),
        "at_least_180d": sum(1 for s in spans if s >= 180),
        "at_least_365d": sum(1 for s in spans if s >= 365),
        "older_than_365d": sum(1 for s in spans if s > 365),
        "measured_count": len(spans),
        "none_at_90d": sum(1 for s in spans if s >= 90) == 0,
    }


def measure_primary_archive(history: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """Depth of the archive the 90d gate is actually applied to."""
    rows = [row for series in history.values() for row in series]
    event_times = [t for t in (whv.event_ts(r) for r in rows) if t]

    observations = rhd.asset_observations(history)
    multi = {k: v for k, v in observations.items() if len(v) >= 2}
    asset_spans = [rhd.asset_history_days(v) for v in multi.values()]

    wallet_spans: list[float] = []
    for series in history.values():
        times = [t for t in (whv.event_ts(r) for r in series) if t]
        if times:
            wallet_spans.append((max(times) - min(times)) / DAY_SECONDS)

    chains: dict[str, int] = {}
    for row in rows:
        chains[str(row.get("chain") or "")] = chains.get(str(row.get("chain") or ""), 0) + 1

    assets_by_chain_sets: dict[str, set[str]] = {}
    for row in rows:
        token = row.get("token") if isinstance(row.get("token"), dict) else {}
        base_token = row.get("base_token") if isinstance(row.get("base_token"), dict) else {}
        address = (
            row.get("token_address") or row.get("base_address") or row.get("address")
            or token.get("address") or base_token.get("address")
        )
        if address:
            chain = str(row.get("chain") or "").strip().lower() or "(none)"
            assets_by_chain_sets.setdefault(chain, set()).add(str(address).strip().lower())
    assets_by_chain = {
        chain: len(addresses) for chain, addresses in sorted(assets_by_chain_sets.items())
    }

    with_trade_ts = sum(1 for r in rows if whv.has_trade_timestamp(r))
    with_price = sum(1 for r in rows if whv.event_price(r))

    archive_span = (max(event_times) - min(event_times)) / DAY_SECONDS if event_times else 0.0

    return {
        "artifact": PRIMARY_ARCHIVE.name,
        "provider": "gmgn",
        "unique_wallets": len(history),
        "reconstructed_rows": len(rows),
        "rows_with_price": with_price,
        "rows_with_trade_timestamp": with_trade_ts,
        "rows_without_trade_timestamp": len(rows) - with_trade_ts,
        "unique_assets": len(observations),
        "assets_with_two_or_more_observations": len(multi),
        "earliest_event_ts": min(event_times) if event_times else None,
        "earliest_event_iso": iso(min(event_times) if event_times else None),
        "latest_event_ts": max(event_times) if event_times else None,
        "latest_event_iso": iso(max(event_times) if event_times else None),
        "archive_span_days": round(archive_span, 4),
        "asset_span_days_percentiles": _percentiles(asset_spans),
        "asset_span_buckets": bucket_counts(asset_spans),
        "wallet_span_days_percentiles": _percentiles(wallet_spans),
        "wallet_span_buckets": bucket_counts(wallet_spans),
        "wallets_with_at_least_three_rows": sum(
            1 for series in history.values() if len(series) >= 3
        ),
        "wallets_with_repeated_activity": sum(
            1 for series in history.values() if len(series) >= 2
        ),
        "coverage_by_chain_rows": dict(sorted(chains.items())),
        "coverage_by_chain_assets": dict(sorted(assets_by_chain.items())),
        "provider_field_populated": 0,
        "provider_note": (
            "No row carries a 'source' field, so provider attribution is by "
            "file of origin (gmgn) rather than by row. Recorded rather than "
            "guessed."
        ),
    }


def measure_secondary(name: str, kind: str) -> dict[str, Any]:
    """Depth of an inventoried secondary dataset. Tolerates shape differences.

    Walks whatever nested structure the file uses and collects every timestamp,
    because the point is the file's time span, not a particular schema.
    """
    path = HERE / name
    if not path.exists():
        return {"artifact": name, "kind": kind, "present": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {"artifact": name, "kind": kind, "present": True, "readable": False}

    times: list[int] = []

    def walk(node: Any) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                if key in ("timestamp", "trade_timestamp", "entry_timestamp",
                           "last_seen", "fetched_at", "ts") and isinstance(value, (int, float)):
                    times.append(int(value))
                else:
                    walk(value)
        elif isinstance(node, Sequence) and not isinstance(node, (str, bytes)):
            for item in node:
                walk(item)

    walk(data)

    if isinstance(data, Mapping):
        top_level_count = len(data)
    elif isinstance(data, Sequence):
        top_level_count = len(data)
    else:
        top_level_count = 0

    span = (max(times) - min(times)) / DAY_SECONDS if times else 0.0
    return {
        "artifact": name,
        "kind": kind,
        "present": True,
        "readable": True,
        "top_level_entries": top_level_count,
        "timestamps_found": len(times),
        "earliest_ts": min(times) if times else None,
        "earliest_iso": iso(min(times) if times else None),
        "latest_ts": max(times) if times else None,
        "latest_iso": iso(max(times) if times else None),
        "span_days": round(span, 4),
        "span_buckets": bucket_counts([span]) if times else None,
        "usable_as_wallet_trade_history": False,
        "substitution_note": (
            "Measured for depth only. Not established as a per-asset wallet "
            "trade history, so it is not counted as a source of the missing "
            "coverage."
        ),
    }


def build_report(history: Mapping[str, Sequence[Mapping[str, Any]]]) -> dict[str, Any]:
    """Assemble the audit. Pure function of the files on disk."""
    primary = measure_primary_archive(history)
    secondary = [measure_secondary(s["name"], s["kind"]) for s in SECONDARY_SOURCES]

    # This is a historical coverage comparison, not the production discovery gate.
    gate_days = AUDIT_COMPARISON_WINDOW_DAYS
    production_gate_days = rhd.MIN_ASSET_HISTORY_DAYS
    asset_buckets = primary["asset_span_buckets"]
    archive_span = primary["archive_span_days"]
    max_asset_span = primary["asset_span_days_percentiles"]["max"] or 0.0

    discovery: dict[str, Any] = {"present": False}
    if DISCOVERY_ARTIFACT.exists():
        committed = json.loads(DISCOVERY_ARTIFACT.read_text(encoding="utf-8"))
        totals = committed.get("totals") or {}
        discovery = {
            "present": True,
            "artifact": DISCOVERY_ARTIFACT.name,
            "gate_days": (committed.get("eligibility") or {}).get("min_asset_history_days"),
            "assets_eligible": totals.get("assets_eligible"),
            "assets_rejected_short_history": totals.get("assets_rejected_short_history"),
            "candidate_count": committed.get("candidate_count"),
            "ungated_diagnostics": committed.get("diagnostics") or {},
            "orders_enabled": committed.get("orders_enabled"),
        }

    widest_secondary = max(
        (s.get("span_days") or 0.0 for s in secondary if s.get("present")),
        default=0.0,
    )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": MODE,
        "orders_enabled": False,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "methodology": METHODOLOGY,
        "limitations": LIMITATIONS,
        "depth_buckets_days": list(DEPTH_BUCKETS_DAYS),
        "sources": {
            "primary": primary,
            "secondary": secondary,
        },
        "findings": {
            "widest_asset_span_days": round(max_asset_span, 4),
            "widest_wallet_span_days":
                primary["wallet_span_days_percentiles"]["max"],
            "primary_archive_span_days": round(archive_span, 4),
            "widest_secondary_dataset_span_days": round(widest_secondary, 4),
            "eligible_assets_at_90d": asset_buckets["at_least_90d"],
            "eligible_assets_at_180d": asset_buckets["at_least_180d"],
            "eligible_assets_at_365d": asset_buckets["at_least_365d"],
            "assets_older_than_365d": asset_buckets["older_than_365d"],
            "max_possible_asset_span_from_this_archive_days": round(archive_span, 4),
            "ninety_day_coverage_present": bool(asset_buckets["at_least_90d"]),
            "widening_window_would_help": False,
            "widening_window_rationale": (
                f"{asset_buckets['at_least_90d']} assets reach 90d coverage, "
                f"{asset_buckets['at_least_180d']} reach 180d, and "
                f"{asset_buckets['at_least_365d']} reach 365d. The widest asset "
                f"spans {round(max_asset_span, 2)} days; the whole archive spans "
                f"{round(archive_span, 2)} days. These are coverage measurements, "
                "not production eligibility requirements: current discovery has "
                "no 90-day minimum."
            ),
        },
        "coverage_under_90d_comparison": {
            "comparison_window_days": gate_days,
            "gate_location": "historical 90-day coverage comparison only; not a production eligibility gate",
            "production_min_asset_history_days": production_gate_days,
            "production_gate_modified_by_this_audit": False,
            "assets_scanned": primary["unique_assets"],
            "assets_with_priced_history": primary["assets_with_two_or_more_observations"],
            "assets_with_90d_coverage": asset_buckets["at_least_90d"],
            "assets_below_90d_coverage":
                primary["unique_assets"] - asset_buckets["at_least_90d"],
            "exact_cause": (
                f"{primary['unique_assets'] - asset_buckets['at_least_90d']} assets have "
                f"less than {gate_days}-day observed coverage. The longest is "
                f"{round(max_asset_span, 4)} days and the whole archive spans "
                f"{round(archive_span, 4)} days. This is a coverage measurement only: "
                f"production discovery now uses a {production_gate_days}-day minimum "
                "and does not reject assets for having less than 90 days."
            ),
        },
        "population_comparison": {
            "ungated_diagnostic": (discovery.get("ungated_diagnostics") or {}),
            "gated_deliverable": {
                "assets_eligible": discovery.get("assets_eligible"),
                "candidate_count": discovery.get("candidate_count"),
            },
            "interpretation": (
                "The committed discovery artifact is a historical snapshot of the "
                "former 90-day rule. Current production discovery uses observed "
                "history with at least two valid price observations and no 90-day "
                "minimum. The 90-day bucket below is coverage context only, not "
                "current eligibility or a reason to discard pre-move behaviour."
            ),
            "caveat": (
                "Ungated numbers are derived from sparse observed trade-price "
                "rows, not a continuous market-price series. Collector-time "
                "fallbacks and gaps between observations limit confidence; "
                "these figures quantify discovery leads, not proven wallet "
                "performance."
            ),
        },
        "window_feasibility": {
            "90d_supported_by_data_present": bool(asset_buckets["at_least_90d"]),
            "180d_supported_by_data_present": bool(asset_buckets["at_least_180d"]),
            "365d_supported_by_data_present": bool(asset_buckets["at_least_365d"]),
            "older_than_365d_present": bool(asset_buckets["older_than_365d"]),
            "any_window_at_or_above_90d_supported": bool(asset_buckets["at_least_90d"]),
            "maximum_window_supportable_by_current_data_days": round(archive_span, 4),
            "conclusion": (
                "No. A 180d or 365d run is not technically supported by data "
                "already present, and cannot become supported by any change to "
                "the gate. Both require history the repository does not hold: the "
                f"widest asset spans {round(max_asset_span, 4)} days and the "
                f"archive itself {round(archive_span, 4)} days."
            ),
        },
        "missing_coverage": {
            "required_for_90d_days": max(0.0, round(gate_days - max_asset_span, 4)),
            "required_for_180d_days": max(0.0, round(180 - max_asset_span, 4)),
            "required_for_365d_days": max(0.0, round(365 - max_asset_span, 4)),
            "gap_in_days_for_widest_asset": max(0.0, round(gate_days - max_asset_span, 4)),
            "what_is_missing": (
                f"{primary['unique_assets'] - asset_buckets['at_least_90d']} assets "
                "remain below 90 days of observed coverage. More historical wallet "
                "trade rows are needed for those assets; this coverage measurement "
                "does not gate current discovery."
            ),
            "candidate_sources_capable_of_supplying_it": [
                {
                    "provider": "gmgn",
                    "already_integrated": True,
                    "evidence": "gmgn_wallet_history.json and gmgn_layer.py",
                    "status": "already_in_use_but_narrow_window",
                    "note": (
                        "Already the source of the committed archive. Its "
                        "measured coverage is reported above; a deeper backfill "
                        "of the same provider's trade history is the most direct "
                        "route. Whether its API can page further back is untested "
                        "here and no provider was added."
                    ),
                },
                {
                    "provider": "solscan",
                    "already_integrated": False,
                    "evidence": "no committed artifact in repository",
                    "status": "candidate_only",
                    "note": (
                        "Named in the project architecture for Solana wallet "
                        "intelligence. No committed Solana trade history exists, "
                        "so it cannot be assessed from data on disk."
                    ),
                },
                {
                    "provider": "goldrush",
                    "already_integrated": False,
                    "evidence": "no committed artifact in repository",
                    "status": "candidate_only",
                    "note": (
                        "Named in the project architecture. No committed artifact, "
                        "so its historical depth is unknown from data present."
                    ),
                },
                {
                    "provider": "nansen",
                    "already_integrated": False,
                    "evidence": "nansen_backfill.py, nansen_test_result.txt",
                    "status": "candidate_only",
                    "note": (
                        "A backfill script and a test result file exist but no "
                        "committed dataset. Historical depth unverified from "
                        "data on disk."
                    ),
                },
            ],
            "no_provider_added_by_this_audit": True,
        },
        "classification": {
            "A_data_actually_present": {
                "definition": "Trades and observations stored in this repository now.",
                "unique_wallets": primary["unique_wallets"],
                "reconstructed_rows": primary["reconstructed_rows"],
                "unique_assets": primary["unique_assets"],
                "real_span_days": round(archive_span, 4),
                "wallets_with_repeated_activity": primary["wallets_with_repeated_activity"],
            },
            "B_data_theoretically_discoverable": {
                "definition": (
                    "What the present archive could yield if the history gate "
                    "were removed. Measured, real, but not yet trustworthy at "
                    "this width."
                ),
                "plus20_events": (discovery.get("ungated_diagnostics") or {}).get("plus20_events"),
                "wallets_observed_before_moves":
                    (discovery.get("ungated_diagnostics") or {}).get(
                        "wallets_observed_before_moves"),
                "wallets_with_repeated_independent_events":
                    (discovery.get("ungated_diagnostics") or {}).get(
                        "wallets_with_repeated_independent_events"),
                "caveat": (
                    "Derived from the current archive's observed coverage; "
                    "treat as a measurement of the shortfall, not as evidence "
                    "of edge."
                ),
            },
            "C_data_with_90d_observed_coverage": {
                "definition": (
                    "Assets with at least 90 days of observed coverage in this audit; "
                    "this is not the current production discovery gate."
                ),
                "assets_with_90d_coverage": asset_buckets["at_least_90d"],
                "candidates_in_committed_legacy_snapshot": discovery.get("candidate_count"),
                "note": "Coverage bucket only; current discovery has no 90-day minimum.",
            },
        },
        "provenance": {
            "primary_archive": PRIMARY_ARCHIVE.name,
            "primary_archive_md5": file_md5(PRIMARY_ARCHIVE),
            "primary_archive_bytes": len(file_payload(PRIMARY_ARCHIVE)),
            "discovery_artifact": DISCOVERY_ARTIFACT.name,
            "registry_read_only_reference": REGISTRY.name,
            "registry_mutated": False,
            "datasets_mutated": False,
            "gate_mutated": False,
            "production_logic_mutated": False,
        },
        "determinism": {
            "non_deterministic_fields": list(NON_DETERMINISTIC),
            "digest": "sha256 over the report minus " + ", ".join(NON_DETERMINISTIC),
            "payload_sha256": "",
            "note": (
                "generated_at is the only wall-clock field, so rebuilding from "
                "unchanged files reproduces payload_sha256 exactly."
            ),
        },
    }
    report["determinism"]["payload_sha256"] = payload_digest(report)
    return report


REPORT = HERE / "historical_depth_audit.json"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify", action="store_true", help="rebuild and compare, do not write")
    args = parser.parse_args(argv)

    before = file_md5(PRIMARY_ARCHIVE)
    history, _source_md5, _source_bytes, _source_artifact = rhd.read_primary_archive(
        compressed_path=PRIMARY_ARCHIVE
    )
    report = build_report(history)

    findings = report["findings"]
    elig = report["coverage_under_90d_comparison"]
    print(f"primary archive            : {PRIMARY_ARCHIVE.name} ({report['provenance']['primary_archive_md5']})")
    print(f"unique wallets             : {report['sources']['primary']['unique_wallets']}")
    print(f"reconstructed rows         : {report['sources']['primary']['reconstructed_rows']}")
    print(f"unique assets              : {report['sources']['primary']['unique_assets']}")
    print(f"archive span               : {findings['primary_archive_span_days']} days")
    print(f"widest asset span          : {findings['widest_asset_span_days']} days")
    print(f"widest wallet span         : {findings['widest_wallet_span_days']} days")
    print(f"assets >= 90d / 180d / 365d: {findings['eligible_assets_at_90d']} / "
          f"{findings['eligible_assets_at_180d']} / {findings['eligible_assets_at_365d']}")
    print(f"assets older than 365d     : {findings['assets_older_than_365d']}")
    print(f"90d coverage comparison    : {elig['comparison_window_days']} days")
    print(f"assets with 90d coverage   : {elig['assets_with_90d_coverage']}")
    print(f"orders_enabled             : {report['orders_enabled']}")
    print(f"payload_sha256             : {report['determinism']['payload_sha256']}")

    if args.verify:
        if not REPORT.exists():
            print(f"FAIL: no committed report at {REPORT.name}")
            return 1
        committed = json.loads(REPORT.read_text(encoding="utf-8"))
        got = report["determinism"]["payload_sha256"]
        want = (committed.get("determinism") or {}).get("payload_sha256")
        if got != want:
            print(f"FAIL: digest moved {want} -> {got}")
            return 1
        for section in ("sources", "findings", "coverage_under_90d_comparison",
                        "window_feasibility", "missing_coverage", "classification"):
            if committed.get(section) != report.get(section):
                print(f"FAIL: section moved: {section}")
                return 1
        print(f"OK: deterministic reproduction confirmed ({got[:16]}...)")
        return 0

    after = file_md5(PRIMARY_ARCHIVE)
    if after != before:
        raise SystemExit(f"source archive changed during the run: {before} -> {after}")
    REPORT.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"wrote {REPORT.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())