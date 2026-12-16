# Assistant workflow dispatch bridge

This bridge lets the repository owner request a manual GitHub Actions run through a newly opened issue. It does not expose a general-purpose command runner.

## Request protocol

A no-op bridge self-test verifies dispatch without running the scanner or backfill:

```json
{
  "workflow": "assistant-bridge-self-test.yml",
  "inputs": {
    "test_id": "bridge-check-001"
  }
}
```

This test workflow only prints a success message and the supplied test ID.

Create an issue with the exact title:

`[assistant-run]`

Use a raw JSON object as the issue body. The body must contain exactly `workflow` and `inputs`.

Manual one-time scan:

```json
{
  "workflow": "manual-one-time-scan.yml",
  "inputs": {
    "rank_range": "all",
    "filter": "all"
  }
}
```

GMGN wallet backfill (only when separately requested):

```json
{
  "workflow": "gmgn-wallet-backfill.yml",
  "inputs": {
    "wallet": "0x0000000000000000000000000000000000000000",
    "chain": "eth",
    "limit": "100"
  }
}
```

The example wallet above is a format placeholder, not a recommended backfill target.

## Security controls

- Only issue author and event sender `davouditaher-blip` are accepted.
- The repository name is fixed to `davouditaher-blip/fil-before-pump`.
- Only the three workflow filenames above are allowlisted; the target ref is always `main`.
- Input names, values, wallet format, and backfill page limit are validated before dispatch.
- Extra JSON keys, duplicate keys, arbitrary refs, arbitrary workflow names, and oversized bodies are rejected.
- The bridge uses the short-lived repository-scoped `GITHUB_TOKEN`; it does not require a PAT or a new repository secret.
- The bridge has only `contents: read`, `actions: write`, and `issues: write`.
- The bridge does not enable disabled workflows or schedules.
- The bridge does not turn on live orders. The manual scan workflow explicitly sets `LIVE_ORDERS_ENABLED: "False"` and `PAPER_TRADING_ENABLED: "0"`.
- Backfill is not run automatically. It requires a separate explicit request.

The issue is commented on and closed after dispatch is accepted. A successful dispatch request is not the same as a successful target workflow run; inspect the Actions run for its final result.

## Activation

This workflow must first be reviewed and merged into `main`, because GitHub only starts a workflow from the default branch. The repository must permit the workflow token's requested write permissions. No workflow is dispatched by installing this bridge.
