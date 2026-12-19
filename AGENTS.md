# Fil Before Pump — OpenCode Autonomous Engineering Protocol

## Role
OpenCode is the execution engineer for this repository. The project owner/architect is ChatGPT. Work from the repository state and the architecture defined below.

## Autonomous workflow
When this repository is opened in OpenCode, read this file first.

For each assigned project task:
1. Inspect the existing implementation before editing.
2. Preserve working behavior and historical data.
3. Make the smallest coherent set of changes required.
4. Run relevant validation/tests after changes.
5. Fix failures caused by your changes before stopping.
6. Never expose, print, commit, or request secret/API-key values.
7. Do not delete historical datasets or workflow artifacts unless explicitly instructed.
8. Do not enable live trading or trade execution.
9. Prefer read-only wallet intelligence and paper/replay validation.
10. Commit completed coherent changes with a clear message when repository write access is available.
11. End every task with a concise report: changed files, tests run, results, remaining blockers, and recommended next task.

## Project architecture
The target is a Wallet Intelligence + Pre-Pump Auto-Trading Engine, not a simple technical-analysis bot or copy trader.

Signal priority:
Smart Money -> shared/common wallets -> wallet history -> exit/distribution status -> whale activity -> volume.

Technical indicators must not reject a strong wallet candidate and should not be part of the primary Telegram full output.

Universe:
- Binance perpetual/futures
- Bybit perpetual/futures
- Gate perpetual/futures as fallback
- Top 300 assets
- Exclude stablecoins, tokenized stocks, and gold-backed tokens

Wallet intelligence:
- GMGN
- Solscan
- GoldRush
- Shared-wallet clustering
- Wallet quality/history
- Pre-pump historical evidence where available
- Holding / partial selling / exit-distribution / unknown states
- Historical replay and forward-only validation

Volume:
- Use 24h, previous 1 day, and previous 2 days for the visible report.
- Longer history may remain internal for intelligence and validation.
- 3-day data is context, not a hard exclusion.

Telegram:
- Persian-friendly output where practical.
- Show BTC/ETH regime context.
- Show high-quality early candidates without requiring a prior price pump.
- Include the 30-minute repeated/shared-wallet intelligence report.

Safety:
- No live order execution unless explicitly authorized in a future task.
- Never weaken safety gates merely to make a test pass.
- Never fabricate wallet activity, historical performance, or provider data.

## Completion behavior
Do not stop at superficial formatting changes. When a task says to continue building the project, trace dependencies, implement the next coherent stage, validate it, and report the exact remaining work.

If requirements conflict with existing code, preserve the architecture above and report the conflict before making a destructive change.

## Current handoff
At the beginning of a new OpenCode session, inspect the repository and determine:
- what is already implemented,
- what is partially implemented,
- what is broken,
- and the next highest-priority implementation step.

Do not ask the user to manually rediscover repository state when it can be determined from the codebase.

## Codex review finding lifecycle (mandatory)

A Codex finding is not automatically a current defect merely because its thread remains visible in a pull request.

Before changing code for any review finding:
1. Identify the exact commit SHA reviewed by the finding/review and the current PR head SHA.
2. Reproduce the claim against the current PR head, not the historical diff or the line number from an older commit.
3. Search existing review threads and the review ledger for the same underlying invariant/failure mode. Treat wording changes or moved line numbers as the same finding when the root cause is the same.
4. Classify it as exactly one of:
   - `NEW_CURRENT`: demonstrably reproducible on current HEAD;
   - `FIXED_ON_HEAD`: the current implementation and a regression test prove the issue is fixed;
   - `STALE_OLD_HEAD`: it only applied to an earlier commit and no longer reproduces;
   - `DUPLICATE`: same root cause as an already tracked finding;
   - `NOT_REPRODUCIBLE`: insufficient evidence or the claim is incorrect.
5. Only `NEW_CURRENT` findings may trigger code changes. Do not re-implement fixes for `FIXED_ON_HEAD`, `STALE_OLD_HEAD`, or `DUPLICATE` findings.
6. Every accepted fix must include a regression test that fails before the fix and passes on the new head. Record the fix commit SHA and test name.
7. Resolve an inline thread only after verifying the fix on the current head (or documenting why it is stale/duplicate). Never resolve a genuinely current finding merely to clean up the PR.
8. After each new commit, review only the new head. Re-check unresolved findings against that head; do not carry forward old conclusions without revalidation.

### Finding identity and ledger

Use a stable finding identity based on the affected invariant/root cause (not comment wording, file line, or review commit). Maintain one canonical record per root cause with: short ID, invariant, first-seen commit, latest-reviewed commit, status, evidence/current reproduction, regression test, fix commit, and linked review-thread IDs. Link repeated Codex comments to the canonical record instead of opening duplicate remediation work.

### Required Codex review request

When requesting a review, explicitly provide the exact target HEAD SHA and ask Codex to:
- inspect only that commit's current tree;
- verify each claim against current code and tests;
- report only reproducible `NEW_CURRENT` findings;
- identify repeated findings by canonical root cause;
- label historical findings `STALE_OLD_HEAD` or `FIXED_ON_HEAD` and cite the current code/test evidence;
- avoid repeating resolved or already-fixed findings;
- not run scans, Backfill, paper simulations, or live execution unless separately authorized.

A review receipt is not a clean review. A finding is considered closed only when its current-head status and evidence are recorded and its review thread is resolved. Keep live execution disabled.
### Canonical ledger contract

The machine-readable canonical ledger is `codex_review_ledger.json` at the repository root. Every new Codex finding must have a stable ID of the form `CF-<ROOT-CAUSE-SLUG>` and one canonical record containing:
- `finding_id`, `invariant`, `first_seen_commit`, `last_reviewed_commit`, `status`;
- `evidence`, `regression_test`, `fix_commit`, and `review_thread_ids`.

Codex review output must include the finding ID and status for every finding. Repeated wording or changed line numbers must reuse the existing ID. A new ID is allowed only for a demonstrably different root cause. The automated gate checks that a review receipt matches the exact PR head, CI checks have completed successfully, and no non-outdated Codex finding thread remains unresolved. Outdated threads are historical context, not current blockers. The gate never silently resolves findings and never enables scans, Backfill, paper simulation, or live execution.
