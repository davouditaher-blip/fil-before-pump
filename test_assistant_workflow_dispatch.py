import importlib.util
import unittest
from pathlib import Path

MODULE_PATH = Path(__file__).parent / ".github" / "scripts" / "dispatch_workflow.py"
SPEC = importlib.util.spec_from_file_location("dispatch_workflow", MODULE_PATH)
DISPATCH = importlib.util.module_from_spec(SPEC)
assert SPEC and SPEC.loader
SPEC.loader.exec_module(DISPATCH)
RequestError = DISPATCH.RequestError
validate_request = DISPATCH.validate_request

OWNER = "davouditaher-blip"
REPO = "davouditaher-blip/fil-before-pump"


def issue(body, title="[assistant-run]", author=OWNER, state="open"):
    return {
        "title": title,
        "body": body,
        "state": state,
        "user": {"login": author},
    }


class DispatchValidationTests(unittest.TestCase):
    def test_accepts_manual_scan(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"top100","filter":"smart"}}'
        workflow, inputs = validate_request(issue(body), {"login": OWNER}, REPO, body)
        self.assertEqual(workflow, "manual-one-time-scan.yml")
        self.assertEqual(inputs["rank_range"], "top100")

    def test_accepts_bridge_self_test(self):
        body = '{"workflow":"assistant-bridge-self-test.yml","inputs":{"test_id":"bridge-check-001"}}'
        workflow, inputs = validate_request(issue(body), {"login": OWNER}, REPO, body)
        self.assertEqual(workflow, "assistant-bridge-self-test.yml")
        self.assertEqual(inputs["test_id"], "bridge-check-001")

    def test_accepts_valid_evm_backfill(self):
        body = '{"workflow":"gmgn-wallet-backfill.yml","inputs":{"wallet":"0x' + "a" * 40 + '","chain":"eth","limit":"100"}}'
        workflow, inputs = validate_request(issue(body), {"login": OWNER}, REPO, body)
        self.assertEqual(workflow, "gmgn-wallet-backfill.yml")
        self.assertEqual(inputs["limit"], "100")

    def test_rejects_non_owner(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"all","filter":"all"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body, author="someone-else"), {"login": OWNER}, REPO, body)

    def test_rejects_non_owner_sender(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"all","filter":"all"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": "someone-else"}, REPO, body)

    def test_rejects_other_repository(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"all","filter":"all"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, "other/repo", body)

    def test_rejects_unknown_workflow(self):
        body = '{"workflow":"arbitrary.yml","inputs":{}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)

    def test_rejects_invalid_choice(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"all","filter":"shell"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)

    def test_rejects_extra_input_keys(self):
        body = '{"workflow":"manual-one-time-scan.yml","inputs":{"rank_range":"all","filter":"all","ref":"other-branch"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)

    def test_rejects_invalid_wallet(self):
        body = '{"workflow":"gmgn-wallet-backfill.yml","inputs":{"wallet":"not-a-wallet","chain":"eth","limit":"100"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)

    def test_rejects_out_of_range_limit(self):
        body = '{"workflow":"gmgn-wallet-backfill.yml","inputs":{"wallet":"0x' + "b" * 40 + '","chain":"eth","limit":"201"}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)

    def test_rejects_duplicate_json_keys(self):
        body = '{"workflow":"manual-one-time-scan.yml","workflow":"gmgn-wallet-backfill.yml","inputs":{}}'
        with self.assertRaises(RequestError):
            validate_request(issue(body), {"login": OWNER}, REPO, body)


if __name__ == "__main__":
    unittest.main()
