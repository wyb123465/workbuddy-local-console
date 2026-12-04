"""Reward observation tests: no actual model requests or reward claims."""
import http.client
import json
import threading
import unittest
from unittest.mock import patch

import credit_expiry
import dashboard
import reward_tracker as tracker
from test_reliability import TemporaryState
from test_international import credential

NOW = 1792281600  # 2026-10-18 08:00 UTC+8


def resource(name="Daily Active Reward", amount=30, remaining=30, identifier="daily-1", issued=None, cycle=""):
    return tracker.resource_record({"ResourceId": identifier, "PackageName": name},
        remaining, amount, (NOW if issued is None else issued) * 1000, (NOW + 86400 * 30) * 1000, cycle)


class RewardEvidenceTests(TemporaryState):
    def test_amount_or_generic_bonus_name_is_not_daily_reward(self):
        for name in ("Bonus Pack", "Free Plan Subscription", "Welcome 30 credits", "Pro Plan Trial"):
            with self.subTest(name=name):
                self.assertNotEqual(tracker.classify_name(name), "daily_activity")
        tracker.observe(self.root, "intl.json", [resource("Bonus Pack")], checked_at=NOW)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW)
        self.assertEqual(view["status"], "observing")
        self.assertEqual(view["rewardRecords"], [])

    def test_initial_snapshot_is_baseline_and_repeat_does_not_duplicate(self):
        records = [resource("Bonus Pack", 1000, 900, "gift")]
        tracker.observe(self.root, "intl.json", records, checked_at=NOW)
        tracker.observe(self.root, "intl.json", records, checked_at=NOW + 300)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW)
        self.assertEqual(len(view["records"]), 1)
        self.assertTrue(view["records"][0]["initial"])
        self.assertEqual(view["unclassifiedNewRecords"], 0)

    def test_explicit_new_reward_is_identified_even_when_already_spent(self):
        tracker.observe(self.root, "intl.json", [], checked_at=NOW)
        tracker.observe(self.root, "intl.json", [resource(remaining=0)], checked_at=NOW + 300)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW + 300)
        self.assertEqual(view["status"], "reward_found")
        self.assertEqual(view["rewardRecords"][0]["amount"], 30)
        self.assertFalse(view["rewardRecords"][0]["initial"])

    def test_query_failure_keeps_previous_evidence(self):
        tracker.observe(self.root, "intl.json", [resource()], checked_at=NOW)
        tracker.observe(self.root, "intl.json", None, successful=False, checked_at=NOW + 300)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW + 300)
        self.assertEqual(view["status"], "query_failed")
        self.assertEqual(len(view["rewardRecords"]), 1)
        self.assertEqual(view["lastCheckedAt"], NOW)

    def test_past_reward_does_not_confirm_todays_manual_note(self):
        tracker.observe(self.root, "intl.json", [resource(issued=NOW - 86400)], checked_at=NOW)
        tracker.mark_client_usage(self.root, "intl.json", now=NOW)
        account = tracker.read_state(self.root)["accounts"]["intl.json"]
        self.assertEqual(tracker.account_view(account, NOW)["status"], "awaiting_settlement")
        self.assertEqual(tracker.account_view(account, NOW + 86400)["status"], "not_confirmed")

    def test_next_day_reward_record_can_confirm_pending_note(self):
        tracker.mark_client_usage(self.root, "intl.json", now=NOW)
        tracker.observe(self.root, "intl.json", [resource(issued=NOW + 86400)], checked_at=NOW + 86400)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW + 86400)
        self.assertEqual(view["status"], "reward_found")
        self.assertEqual(view["clientUsageNote"]["source"], "user_note")

    def test_same_resource_new_cycle_is_a_separate_observation(self):
        first = resource("Free Plan Subscription", 100, 99, "subscription", cycle="2026-10")
        second = resource("Free Plan Subscription", 100, 100, "subscription", cycle="2026-11")
        self.assertNotEqual(first["id"], second["id"])
        tracker.observe(self.root, "intl.json", [first], checked_at=NOW)
        tracker.observe(self.root, "intl.json", [second], checked_at=NOW + 300)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW)
        self.assertEqual(len(view["records"]), 2)
        self.assertEqual(view["rewardRecords"], [])

    def test_resource_allowlist_excludes_credentials_and_personal_identifiers(self):
        package = {"ResourceId": "r", "PackageName": "Bonus Pack", "accessToken": "secret",
                   "Uin": "private", "AccountId": "private"}
        record = tracker.resource_record(package, 1, 1, NOW * 1000, None)
        serialized = json.dumps(record)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("private", serialized)

    def test_empty_or_zero_value_reward_does_not_claim_credited_balance(self):
        tracker.observe(self.root, "intl.json", [resource(amount=0, remaining=0)], checked_at=NOW)
        view = tracker.account_view(tracker.read_state(self.root)["accounts"]["intl.json"], NOW)
        self.assertEqual(view["status"], "observing")

    def test_no_query_data_is_not_a_failed_reward(self):
        self.assertEqual(tracker.account_view({}, NOW)["status"], "awaiting_data")


class RewardPipelineTests(TemporaryState):
    def test_spent_resource_is_collected_but_not_scheduled_as_balance(self):
        self.write("pool/workbuddy-intl.json", credential())
        responses = [{"data": {"Packages": []}}, {"data": {"Accounts": [{
            "ResourceId": "spent", "PackageName": "Daily Activity Reward", "CreateTime": NOW * 1000,
            "CapacitySizePrecise": 30, "CapacityRemainPrecise": 0, "CycleEndTime": (NOW + 86400 * 90) * 1000}]}},
            {"data": {"Accounts": []}}]
        collected = []
        with patch.object(credit_expiry, "_post", side_effect=responses):
            tranches = credit_expiry._fetch_tranches(self.root / "pool/workbuddy-intl.json", resource_records=collected)
        self.assertEqual(tranches, [])
        self.assertEqual(collected[0]["category"], "daily_activity")
        self.assertEqual(collected[0]["amount"], 30)

    def test_cycle_zero_does_not_hide_one_time_resource_precision(self):
        self.assertEqual(credit_expiry._capacity({"CycleCapacityRemainPrecise": 0,
                         "CapacityRemainPrecise": 1000, "CapacityRemain": 2000}, "remaining"), 1000)

    def test_billing_refresh_records_observation_without_chat_calls(self):
        self.write("pool/workbuddy-intl.json", credential())
        responses = [{"data": {"Packages": []}}, {"data": {"Accounts": [{
            "ResourceId": "gift", "PackageName": "Bonus Pack", "CreateTime": NOW * 1000,
            "CapacitySizePrecise": 1000, "CapacityRemainPrecise": 1000,
            "CycleEndTime": 1999999999000}]}}, {"data": {"Accounts": []}}]
        with patch.object(credit_expiry, "_post", side_effect=responses) as post:
            credit_expiry.refresh_cache(["workbuddy-intl.json"], force=True)
        self.assertTrue(all("/billing/" in call.args[2] for call in post.call_args_list))
        account = tracker.read_state(self.root)["accounts"]["workbuddy-intl.json"]
        self.assertEqual(len(account["records"]), 1)
        self.assertEqual(tracker.account_view(account)["rewardRecords"], [])


class RewardAPITests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.write("pool/workbuddy-intl.json", credential())
        self.server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, payload=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, json.dumps(payload) if payload is not None else None,
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_get_is_cached_read_only_and_contains_no_tokens(self):
        with patch.object(credit_expiry, "_post") as post:
            status, data = self.request("GET", "/api/rewards")
            post.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(data["accounts"][0]["status"], "awaiting_data")
        self.assertNotIn("fake-international-access", json.dumps(data))

    def test_manual_note_only_changes_local_state(self):
        with patch.object(credit_expiry, "_post") as post:
            status, data = self.request("POST", "/api/rewards/mark", {"file": "workbuddy-intl.json"})
            post.assert_not_called()
        self.assertEqual(status, 200)
        self.assertEqual(data["accounts"][0]["status"], "awaiting_settlement")

    def test_path_or_unknown_account_cannot_be_marked(self):
        status, _ = self.request("POST", "/api/rewards/mark", {"file": "../auths/workbuddy.json"})
        self.assertEqual(status, 400)
        self.assertFalse((self.root / "reward-state.json").exists())

    def test_refresh_only_invokes_existing_billing_refresh(self):
        with patch.object(credit_expiry, "refresh_cache", return_value={}) as refresh:
            status, _ = self.request("POST", "/api/rewards/refresh", {})
        self.assertEqual(status, 200)
        refresh.assert_called_once_with(["workbuddy-intl.json"], force=True, active={"workbuddy-intl.json"})


if __name__ == "__main__":
    unittest.main()
