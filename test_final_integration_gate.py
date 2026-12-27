"""Safety-contract tests for the final reverse-discovery integration gate."""

from final_integration_gate import validate_reverse_discovery


def valid_artifact():
    return {
        "mode": "REVERSE_HISTORICAL_DISCOVERY_READ_ONLY",
        "orders_enabled": False,
        "provisional_discovery": {
            "status": "OBSERVED_HISTORY_DISCOVERY",
            "eligible_for_proven": False,
            "eligible_for_canonical_candidates": True,
            "required_asset_history_days": 0,
            "candidate_count": 1,
            "returned_candidate_count": 1,
            "candidates": [{
                "wallet": "0xwallet",
                "candidate_status": "OBSERVED_HISTORY_CANDIDATE",
                "eligible_for_proven": False,
            }],
        },
    }


def test_valid_observed_history_discovery_passes_without_promoting_wallets():
    assert validate_reverse_discovery(valid_artifact()) == []


def test_committed_legacy_artifact_remains_valid_until_next_scan():
    artifact = valid_artifact()
    discovery = artifact["provisional_discovery"]
    discovery["status"] = "PROVISIONAL_SHORT_HISTORY"
    discovery["eligible_for_canonical_candidates"] = False
    discovery["required_asset_history_days"] = 90
    discovery["candidates"][0]["candidate_status"] = "PROVISIONAL_SHORT_HISTORY"
    assert validate_reverse_discovery(artifact) == []


def test_missing_provisional_discovery_fails_closed():
    artifact = valid_artifact()
    del artifact["provisional_discovery"]
    assert any("missing provisional_discovery" in e for e in validate_reverse_discovery(artifact))


def test_observed_history_candidate_cannot_be_marked_proven_eligible():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["candidates"][0]["eligible_for_proven"] = True
    errors = validate_reverse_discovery(artifact)
    assert any("can be promoted to PROVEN" in e for e in errors)


def test_observed_history_discovery_rejects_negative_duration():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["required_asset_history_days"] = -1
    errors = validate_reverse_discovery(artifact)
    assert any("minimum duration is invalid" in e for e in errors)


def test_malformed_candidate_collection_fails_closed_without_crashing():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["candidates"] = 7
    errors = validate_reverse_discovery(artifact)
    assert any("candidates is not a list" in error for error in errors)


def test_reverse_discovery_must_remain_read_only():
    artifact = valid_artifact()
    artifact["orders_enabled"] = True
    errors = validate_reverse_discovery(artifact)
    assert any("orders_enabled is not false" in e for e in errors)




def test_discovery_counts_reject_non_integral_json_numbers():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["candidate_count"] = 1.9
    artifact["provisional_discovery"]["returned_candidate_count"] = 1.9
    errors = validate_reverse_discovery(artifact)
    assert any("counts must be JSON integers" in e for e in errors)


def test_discovery_counts_reject_booleans():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["candidate_count"] = True
    errors = validate_reverse_discovery(artifact)
    assert any("counts must be JSON integers" in e for e in errors)


def test_candidate_wallet_must_be_a_non_empty_string():
    for invalid_wallet in ({"address": "0xwallet"}, 123, "", "   ", None):
        artifact = valid_artifact()
        artifact["provisional_discovery"]["candidates"][0]["wallet"] = invalid_wallet
        errors = validate_reverse_discovery(artifact)
        assert any("valid string wallet identity" in e for e in errors)

def test_codex_gate_rechecks_pr_head_before_passing():
    from pathlib import Path

    workflow = (
        Path(__file__).parent
        / ".github" / "workflows" / "codex-current-head-gate.yml"
    ).read_text(encoding="utf-8")
    assert "const { data: latestPr } = await github.rest.pulls.get" in workflow
    assert "latestPr.head.sha === head" in workflow
    assert 'fresh && cleanThreads && ciReady && headStillCurrent ? "PASS" : "BLOCKED"' in workflow


def test_issue_comment_events_use_isolated_codex_gate_concurrency_groups():
    from pathlib import Path

    workflow = (
        Path(__file__).parent
        / ".github" / "workflows" / "codex-current-head-gate.yml"
    ).read_text(encoding="utf-8")
    assert "github.event_name == 'issue_comment' && !(" in workflow
    assert "chatgpt-codex-connector[bot]" in workflow
    assert "contains(github.event.comment.body, 'codex-review-receipt:v1')" in workflow
    assert "&& github.event.comment.id || 'pr-event' }}" in workflow

def test_observed_history_schema_rejects_a_positive_history_gate():
    artifact = valid_artifact()
    artifact["provisional_discovery"]["required_asset_history_days"] = 90
    errors = validate_reverse_discovery(artifact)
    assert any("does not match its schema" in error for error in errors)


def test_legacy_schema_requires_its_declared_ninety_day_threshold():
    artifact = valid_artifact()
    discovery = artifact["provisional_discovery"]
    discovery["status"] = "PROVISIONAL_SHORT_HISTORY"
    discovery["eligible_for_canonical_candidates"] = False
    discovery["required_asset_history_days"] = 0
    discovery["candidates"][0]["candidate_status"] = "PROVISIONAL_SHORT_HISTORY"
    errors = validate_reverse_discovery(artifact)
    assert any("does not match its schema" in error for error in errors)
