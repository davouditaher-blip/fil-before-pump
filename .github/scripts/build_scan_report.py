#!/usr/bin/env python3
"""Build a compact, secret-free report for one manual scanner workflow run."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


REPORT_FILES = (
    "gmgn_wallet_history.json.gz",
    "wallet_quality.json",
    "wallet_clusters.json",
    "wallet_radar.json",
    "wallet_signal_profiles.json",
    "trade_readiness.json",
    "reverse_historical_discovery.json",
    "paper_trades.json",
    "paper_performance.json",
    "wallet_performance_memory.json",
    "wallet_paper_feedback.json",
    "historical_replay.json",
    "volume_history.json",
    "futures_volume_history.json",
    "futures_derivatives_history.json",
    "wallet_history.json",
    "wallet_events.json",
)


def _read_json(root: Path, name: str) -> Any:
    path = root / name
    if not path.is_file() or path.suffix == ".gz":
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def build_report(root: Path, env: dict[str, str]) -> dict[str, Any]:
    files = []
    for name in REPORT_FILES:
        path = root / name
        if path.is_file():
            files.append({"name": name, "bytes": path.stat().st_size})

    readiness = _read_json(root, "trade_readiness.json")
    paper = _read_json(root, "paper_trades.json")
    quality = _read_json(root, "wallet_quality.json")
    clusters = _read_json(root, "wallet_clusters.json")
    radar = _read_json(root, "wallet_radar.json")
    profiles = _read_json(root, "wallet_signal_profiles.json")
    replay = _read_json(root, "historical_replay.json")

    rank_range = env.get("BOT_RANK_RANGE", "unknown")
    scan_filter = env.get("BOT_FILTER", "unknown")
    stages = {
        "restore_archive": env.get("STAGE_RESTORE_ARCHIVE", "unavailable"),
        "recover_history": env.get("STAGE_RECOVER_HISTORY", "unavailable"),
        "validate_modules": env.get("STAGE_VALIDATE_MODULES", "unavailable"),
        "wallet_quality": env.get("STAGE_WALLET_QUALITY", "unavailable"),
        "wallet_radar": env.get("STAGE_WALLET_RADAR", "unavailable"),
        "scanner_pass": env.get("STAGE_SCANNER_PASS", "unavailable"),
        "merge_metadata": env.get("STAGE_MERGE_METADATA", "unavailable"),
        "signal_profiles": env.get("STAGE_SIGNAL_PROFILES", "unavailable"),
        "historical_validation": env.get("STAGE_HISTORICAL_VALIDATION", "unavailable"),
        "persist_history": env.get("STAGE_PERSIST_HISTORY", "unavailable"),
    }
    live_disabled = env.get("LIVE_ORDERS_ENABLED", "").strip().lower() in {"0", "false", "no"}
    paper_disabled = env.get("PAPER_TRADING_ENABLED", "").strip().lower() in {"0", "false", "no"}

    summary = {
        "wallet_quality_profiles": len(quality) if isinstance(quality, dict) else None,
        "wallet_cluster_assets": len(clusters.get("assets", {})) if isinstance(clusters, dict) and isinstance(clusters.get("assets"), dict) else None,
        "wallet_radar_entries": len(radar) if isinstance(radar, dict) else None,
        "wallet_signal_profiles": len(profiles.get("profiles", {})) if isinstance(profiles, dict) and isinstance(profiles.get("profiles"), dict) else None,
        "candidate_count": readiness.get("candidate_count") if isinstance(readiness, dict) else None,
        "paper_ready_count": readiness.get("paper_ready_count") if isinstance(readiness, dict) else None,
        "historical_replay_mode": replay.get("mode") if isinstance(replay, dict) else None,
        "paper_open_positions": len(paper.get("open", [])) if isinstance(paper, dict) and isinstance(paper.get("open"), list) else None,
        "paper_closed_positions": len(paper.get("closed", [])) if isinstance(paper, dict) and isinstance(paper.get("closed"), list) else None,
    }
    safety = {
        "live_orders_disabled_by_workflow": live_disabled,
        "paper_trading_disabled_by_workflow": paper_disabled,
        "readiness_orders_enabled": readiness.get("orders_enabled") if isinstance(readiness, dict) else None,
        "paper_orders_enabled": (paper.get("summary") or {}).get("orders_enabled") if isinstance(paper, dict) else None,
    }
    safety["workflow_safety_flags_valid"] = live_disabled and paper_disabled
    if safety["readiness_orders_enabled"] is not None:
        safety["workflow_safety_flags_valid"] = safety["workflow_safety_flags_valid"] and safety["readiness_orders_enabled"] is False
    if safety["paper_orders_enabled"] is not None:
        safety["workflow_safety_flags_valid"] = safety["workflow_safety_flags_valid"] and safety["paper_orders_enabled"] is False

    return {
        "schema_version": 1,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "run": {
            "id": env.get("GITHUB_RUN_ID"),
            "attempt": env.get("GITHUB_RUN_ATTEMPT"),
            "workflow": env.get("GITHUB_WORKFLOW"),
            "status_at_report_step": env.get("SCAN_JOB_STATUS", "unknown"),
            "event": env.get("GITHUB_EVENT_NAME"),
            "ref": env.get("GITHUB_REF"),
            "url": (
                f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                f"{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{env.get('GITHUB_RUN_ID', '')}"
            ),
        },
        "selection": {"rank_range": rank_range, "filter": scan_filter},
        "stages": stages,
        "summary": summary,
        "safety": safety,
        "available_outputs": files,
        "notes": [
            "This report contains aggregate counts and file sizes only; wallet addresses and API secrets are not included.",
            "Missing output files are reported as unavailable and are not treated as zero.",
            "The report step does not run the scanner, backfill, paper trading, or live orders.",
        ],
    }


def render_markdown(report: dict[str, Any]) -> str:
    run = report["run"]
    summary = report["summary"]
    safety = report["safety"]
    lines = [
        "# Fil Before Pump — Scan Run Report",
        "",
        f"- Run: [{run.get('id') or 'unknown'}]({run.get('url')})",
        f"- Status at report step: **{run.get('status_at_report_step')}**",
        f"- Workflow: {run.get('workflow') or 'unknown'}",
        f"- Selection: rank range `{report['selection']['rank_range']}`, filter `{report['selection']['filter']}`",
        f"- Generated (UTC): {report['generated_at']}",
        "",
        "## Pipeline outputs",
    ]
    labels = {
        "wallet_quality_profiles": "Wallet quality profiles",
        "wallet_cluster_assets": "Wallet cluster assets",
        "wallet_radar_entries": "Wallet radar entries",
        "wallet_signal_profiles": "Wallet signal profiles",
        "candidate_count": "Readiness candidates",
        "paper_ready_count": "Paper-ready candidates",
        "historical_replay_mode": "Historical replay mode",
        "paper_open_positions": "Existing paper positions open (read-only)",
        "paper_closed_positions": "Existing paper positions closed (read-only)",
    }
    for key, label in labels.items():
        value = summary.get(key)
        lines.append(f"- {label}: {value if value is not None else 'unavailable'}")
    lines.extend(["", "## Stage-by-stage progress"])
    for stage, outcome in report.get("stages", {}).items():
        lines.append(f"- {stage.replace('_', ' ').title()}: **{outcome}**")
    lines.extend(["", "## Safety"])
    lines.append(f"- Live orders disabled by workflow: **{safety['live_orders_disabled_by_workflow']}**")
    lines.append(f"- Paper trading disabled by workflow: **{safety['paper_trading_disabled_by_workflow']}**")
    lines.append(f"- Readiness orders_enabled: `{safety['readiness_orders_enabled']}`")
    lines.append(f"- Paper orders_enabled: `{safety['paper_orders_enabled']}`")
    lines.append(f"- Workflow safety flags valid: **{safety['workflow_safety_flags_valid']}**")
    lines.extend(["", "## Available output files"])
    if report["available_outputs"]:
        for item in report["available_outputs"]:
            lines.append(f"- `{item['name']}` — {item['bytes']} bytes")
    else:
        lines.append("- No recognized output files were present.")
    lines.extend(["", "## Notes"])
    lines.extend(f"- {note}" for note in report["notes"])
    return "\n".join(lines) + "\n"


def main() -> None:
    root = Path.cwd()
    report_dir = root / "scan-report"
    report_dir.mkdir(parents=True, exist_ok=True)
    report = build_report(root, dict(os.environ))
    (report_dir / "scan_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    (report_dir / "scan_report.md").write_text(render_markdown(report), encoding="utf-8")
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(render_markdown(report))
    print(f"Scan report generated: {report_dir / 'scan_report.md'}")
    print(f"Recognized output files: {len(report['available_outputs'])}")
    print(f"Workflow safety flags valid: {report['safety']['workflow_safety_flags_valid']}")


if __name__ == "__main__":
    main()
