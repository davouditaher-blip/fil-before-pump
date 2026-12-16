#!/usr/bin/env python3
"""Secure, owner-only bridge from GitHub issues to allowlisted workflow_dispatch calls."""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

OWNER = "davouditaher-blip"
REPOSITORY = "davouditaher-blip/fil-before-pump"
API_ROOT = "https://api.github.com"

ALLOWED = {
    "manual-one-time-scan.yml": {
        "required": {"rank_range", "filter"},
        "choices": {
            "rank_range": {"all", "top100", "101_200", "201_300"},
            "filter": {"all", "smart", "whale", "wallet", "volume"},
        },
    },
    "gmgn-wallet-backfill.yml": {
        "required": {"wallet", "chain", "limit"},
        "choices": {"chain": {"eth", "bsc", "base", "sol"}},
    },
    "assistant-bridge-self-test.yml": {
        "required": {"test_id"},
    },
}


class RequestError(ValueError):
    """Raised when an issue is not a valid, authorized dispatch request."""


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise RequestError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def validate_request(
    issue: dict[str, Any],
    sender: dict[str, Any],
    repository: str,
    body: str,
) -> tuple[str, dict[str, str]]:
    if repository != REPOSITORY:
        raise RequestError("Unexpected repository.")
    if issue.get("user", {}).get("login") != OWNER:
        raise RequestError("Only the repository owner may request a workflow run.")
    if sender.get("login") != OWNER:
        raise RequestError("The event sender is not the repository owner.")
    if issue.get("state") != "open" or issue.get("title") != "[assistant-run]":
        raise RequestError("Issue is not an open assistant-run request.")
    if not isinstance(body, str) or len(body) > 4096:
        raise RequestError("Request body is missing or too large.")

    try:
        payload = json.loads(body, object_pairs_hook=_unique_object)
    except (json.JSONDecodeError, RequestError) as exc:
        raise RequestError(f"Request body must be valid JSON: {exc}") from exc

    if not isinstance(payload, dict) or set(payload) != {"workflow", "inputs"}:
        raise RequestError("JSON must contain exactly 'workflow' and 'inputs'.")
    workflow = payload["workflow"]
    inputs = payload["inputs"]
    if not isinstance(workflow, str) or workflow not in ALLOWED:
        raise RequestError("Workflow is not on the allowlist.")
    if not isinstance(inputs, dict):
        raise RequestError("'inputs' must be a JSON object.")

    spec = ALLOWED[workflow]
    if set(inputs) != spec["required"]:
        raise RequestError(f"Invalid inputs for {workflow}.")

    clean: dict[str, str] = {}
    for key, value in inputs.items():
        if not isinstance(value, str) or not value or len(value) > 256:
            raise RequestError(f"Input {key} must be a non-empty string.")
        choices = spec.get("choices", {}).get(key)
        if choices is not None and value not in choices:
            raise RequestError(f"Invalid value for {key}.")
        clean[key] = value

    if workflow == "gmgn-wallet-backfill.yml":
        chain = clean["chain"]
        wallet = clean["wallet"]
        if chain in {"eth", "bsc", "base"}:
            valid_wallet = re.fullmatch(r"0x[a-fA-F0-9]{40}", wallet) is not None
        else:
            valid_wallet = re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", wallet) is not None
        if not valid_wallet:
            raise RequestError("Wallet address does not match the selected chain.")
        if not clean["limit"].isdigit() or not 1 <= int(clean["limit"]) <= 200:
            raise RequestError("Backfill limit must be an integer from 1 to 200.")

    return workflow, clean


def _api_request(token: str, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, str]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        API_ROOT + path,
        data=data,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "fil-before-pump-workflow-dispatch-bridge",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return response.status, response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read(2048).decode("utf-8", errors="replace")
        return exc.code, detail


def _comment(token: str, issue_number: int, message: str) -> None:
    _api_request(
        token,
        "POST",
        f"/repos/{REPOSITORY}/issues/{issue_number}/comments",
        {"body": message[:1000]},
    )


def handle_event(event: dict[str, Any], token: str, repository: str, event_name: str) -> int:
    if event_name != "issues" or event.get("action") != "opened":
        print("Ignored: event is not a newly opened issue.")
        return 0

    issue = event.get("issue") or {}
    issue_number = issue.get("number")
    try:
        workflow, inputs = validate_request(
            issue=issue,
            sender=event.get("sender") or {},
            repository=repository,
            body=issue.get("body") or "",
        )
    except RequestError as exc:
        # Non-owner issues are silently ignored; do not reveal internal policy.
        if issue.get("user", {}).get("login") != OWNER:
            print("Ignored: unauthorized issue author.")
            return 0
        if issue.get("title") != "[assistant-run]":
            print("Ignored: not an assistant-run request.")
            return 0
        if isinstance(issue_number, int) and token:
            _comment(token, issue_number, f"Request rejected: {exc}")
        print(f"Rejected: {exc}")
        return 1

    if not token:
        raise RequestError("GITHUB_TOKEN is unavailable.")
    if not isinstance(issue_number, int):
        raise RequestError("Issue number is missing.")

    dispatch_payload = {"ref": "main", "inputs": inputs}
    status, detail = _api_request(
        token,
        "POST",
        f"/repos/{REPOSITORY}/actions/workflows/{workflow}/dispatches",
        dispatch_payload,
    )
    if status != 204:
        safe_detail = " ".join(detail.split())[:350]
        message = f"Workflow dispatch failed for {workflow} (HTTP {status}). {safe_detail}"
        _comment(token, issue_number, message)
        print(message)
        return 1

    _comment(
        token,
        issue_number,
        f"Accepted and dispatched **{workflow}** on `main`. "
        "The request was owner-authenticated and matched the workflow/input allowlist. "
        "Check the GitHub Actions page for the run result.",
    )
    _api_request(
        token,
        "PATCH",
        f"/repos/{REPOSITORY}/issues/{issue_number}",
        {"state": "closed"},
    )
    print(f"Dispatched {workflow} on main.")
    return 0


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "--event":
        print("Usage: dispatch_workflow.py --event EVENT_JSON_PATH", file=sys.stderr)
        return 2
    with open(sys.argv[2], "r", encoding="utf-8") as handle:
        event = json.load(handle)
    return handle_event(
        event=event,
        token=os.environ.get("GITHUB_TOKEN", ""),
        repository=os.environ.get("GITHUB_REPOSITORY", ""),
        event_name=os.environ.get("GITHUB_EVENT_NAME", ""),
    )


if __name__ == "__main__":
    raise SystemExit(main())
