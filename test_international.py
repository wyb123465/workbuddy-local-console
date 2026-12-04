"""Offline international station contracts derived from the researched projects."""
import io
import json
import subprocess
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import account_site
import checkin
import credit_expiry
import dashboard
import income
import login_account
import scheduler
import travel
from test_reliability import TemporaryState


def credential(edition="intl", domain=None):
    auth = {"accessToken": "fake-international-access", "refreshToken": "fake-refresh", "expiresAt": 1900000000}
    if domain is not None:
        auth["domain"] = domain
    return {"edition": edition, "auth": auth, "account": {"nickname": "Fake intl account"}}


def missing():
    return urllib.error.HTTPError("https://www.workbuddy.ai/test", 404, "Not found", {}, io.BytesIO())


class StationTests(TemporaryState):
    def test_domain_defaults_follow_edition(self):
        self.assertEqual(account_site.account_domain(credential()), "www.workbuddy.ai")
        self.assertEqual(account_site.account_domain(credential("cn")), "www.codebuddy.cn")

    def test_infers_international_from_domain_for_legacy_credential(self):
        data = credential(domain="www.workbuddy.ai")
        del data["edition"]
        self.assertEqual(account_site.account_edition(data), "intl")

    def test_gateway_aliases_normalize_to_international(self):
        for edition in ("international", "GLOBAL", "workbuddy.ai", " intl "):
            self.assertEqual(account_site.account_edition(credential(edition)), "intl")

    def test_station_conflict_and_unknown_hosts_are_rejected(self):
        for data in (credential("intl", "www.codebuddy.cn"), credential("cn", "www.workbuddy.ai"),
                     credential("intl", "www.workbuddy.ai.example.com"),
                     credential("intl", "https://www.workbuddy.ai@evil.example")):
            with self.subTest(data=data["auth"].get("domain")):
                with self.assertRaises(ValueError): account_site.account_domain(data)

    def test_invalid_credential_does_not_send_requests(self):
        self.write("pool/workbuddy-intl.json", credential("intl", "www.codebuddy.cn"))
        with patch.object(credit_expiry, "_post") as post:
            self.assertIsNone(credit_expiry.fetch_quota(self.root / "pool/workbuddy-intl.json"))
            post.assert_not_called()

    def test_metadata_never_contains_secrets(self):
        self.write("pool/workbuddy-intl.json", credential())
        metadata = account_site.safe_metadata(self.root / "pool/workbuddy-intl.json")
        serialized = json.dumps(metadata)
        self.assertEqual(metadata["edition"], "intl")
        self.assertNotIn("fake-international-access", serialized)
        self.assertNotIn("fake-refresh", serialized)


class InternationalBillingTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.path = self.root / "pool/workbuddy-intl.json"
        self.write("pool/workbuddy-intl.json", credential())

    def test_404_fallback_uses_same_origin_and_v2_path(self):
        with patch.object(credit_expiry, "_post_once", side_effect=[missing(), {"data": {"Packages": []}}]) as post:
            result = credit_expiry._post("https://www.workbuddy.ai", "fake", credit_expiry.SUMMARY_PATH, {})
        self.assertEqual(result["data"]["Packages"], [])
        self.assertEqual([call.args[0] for call in post.call_args_list], ["https://www.workbuddy.ai"] * 2)
        self.assertEqual(post.call_args_list[1].args[2], "/v2" + credit_expiry.SUMMARY_PATH)

    def test_401_403_waf_and_transport_errors_do_not_trigger_path_fallback(self):
        errors = [urllib.error.HTTPError("https://www.workbuddy.ai", code, "Error", {}, io.BytesIO())
                  for code in (401, 403, 429, 500)] + [TimeoutError(), urllib.error.URLError("offline")]
        for error in errors:
            with self.subTest(error=type(error).__name__), patch.object(credit_expiry, "_post_once", side_effect=error) as post:
                with self.assertRaises(Exception):
                    credit_expiry._post("https://www.workbuddy.ai", "fake", credit_expiry.SUMMARY_PATH, {})
                post.assert_called_once()

    def test_domestic_404_does_not_change_existing_routes(self):
        with patch.object(credit_expiry, "_post_once", side_effect=missing()) as post:
            with self.assertRaises(urllib.error.HTTPError):
                credit_expiry._post("https://www.codebuddy.cn", "fake", credit_expiry.SUMMARY_PATH, {})
            post.assert_called_once()

    def test_nested_international_precise_quota(self):
        response = {"code": 0, "data": {"Response": {"Data": {"Accounts": [
            {"CapacitySizePrecise": "100.5", "CapacityRemainPrecise": "27.25"}]}}}}
        with patch.object(credit_expiry, "_post", return_value=response) as post:
            result = credit_expiry.fetch_quota(self.path)
        self.assertEqual(post.call_args.args[0], "https://www.workbuddy.ai")
        self.assertEqual(result["edition"], "intl")
        self.assertEqual((result["total"], result["remaining"], result["used"]), (100.5, 27.25, 73.25))

    def test_summary_route_missing_falls_back_to_combined_resources(self):
        response = {"data": {"Accounts": [{"CapacitySizePrecise": 10, "CapacityRemainPrecise": 5}]}}
        with patch.object(credit_expiry, "_post", side_effect=[missing(), response]) as post:
            result = credit_expiry.fetch_quota(self.path)
        self.assertEqual(result["remaining"], 5)
        self.assertEqual(post.call_args_list[1].args[2], "/billing/meter/get-user-resource")

    def test_nested_authentication_error_is_not_zero_balance(self):
        with patch.object(credit_expiry, "_post", return_value={"data": {"Response": {
                "Error": {"Code": "Unauthorized"}, "Data": {"Accounts": []}}}}) as post:
            self.assertIsNone(credit_expiry.fetch_quota(self.path))
            post.assert_called_once()

    def test_explicit_failure_flag_cannot_clear_balance(self):
        for response in ({"ok": False, "data": {"Packages": []}},
                         {"success": False, "data": {"Accounts": []}},
                         {"data": {"code": "401", "Accounts": []}}):
            with patch.object(credit_expiry, "_post", return_value=response):
                self.assertIsNone(credit_expiry.fetch_quota(self.path))

    def test_billing_request_headers_follow_international_origin(self):
        class Response(io.BytesIO):
            pass
        with patch.object(credit_expiry.urllib.request, "urlopen", return_value=Response(b'{"data":{"Packages":[]}}')) as open_url:
            credit_expiry._post_once("https://www.workbuddy.ai", "fake", credit_expiry.SUMMARY_PATH, {})
        request = open_url.call_args.args[0]
        self.assertEqual(request.get_header("Origin"), "https://www.workbuddy.ai")
        self.assertEqual(request.get_header("X-domain"), "www.workbuddy.ai")
        self.assertEqual(request.get_header("Referer"), "https://www.workbuddy.ai/profile/plans-usage")

    def test_unknown_or_invalid_quota_does_not_become_zero(self):
        for response in ({"data": {}}, {"data": {"Accounts": [{"PackageName": "unknown"}]}},
                         {"data": {"Packages": [{"CycleTotalCapacity": "NaN", "CycleRemainCapacity": 5}]}}):
            with patch.object(credit_expiry, "_post", return_value=response):
                self.assertIsNone(credit_expiry.fetch_quota(self.path))

    def test_domestic_summary_still_parses(self):
        self.write("pool/workbuddy-cn.json", credential("cn"))
        with patch.object(credit_expiry, "_post", return_value={"data": {"Packages": [
                {"CycleTotalCapacity": "50", "CycleRemainCapacity": "12.5"}]}}):
            result = credit_expiry.fetch_quota(self.root / "pool/workbuddy-cn.json")
        self.assertEqual((result["edition"], result["remaining"]), ("cn", 12.5))

    def test_legacy_resource_route_provides_precise_expiry_tranches(self):
        expiry = int(time.time() * 1000) + 86400000
        resource = {"data": {"Response": {"Data": {"Accounts": [{
            "ResourceId": "intl-package", "CapacityRemainPrecise": "2.5", "CycleEndTime": str(expiry)}]}}}}
        with patch.object(credit_expiry, "_post", side_effect=[{"data": {"Packages": []}}, missing(), resource]):
            result = credit_expiry._fetch_tranches(self.path)
        self.assertEqual(result, [{"rid": "intl-package", "expiry_ms": expiry, "remain": 2.5}])

    def test_iso_and_seconds_expiry_formats(self):
        self.assertEqual(credit_expiry._ts_ms(1900000000), 1900000000000)
        self.assertEqual(credit_expiry._ts_ms("2030-01-01T00:00:00Z"), 1893456000000)


class InternationalActivityTests(TemporaryState):
    def setUp(self):
        super().setUp()
        data = credential(domain="www.workbuddy.ai")
        del data["edition"]  # Domain inference must work for both activities.
        self.write("pool/workbuddy-intl.json", data)

    def test_international_checkin_is_skipped_not_reported_as_success(self):
        with patch.object(checkin, "_post") as post:
            result = checkin.run_daily(["workbuddy-intl.json"])["results"]["workbuddy-intl.json"]
            again = checkin.run_daily(["workbuddy-intl.json"])["results"]["workbuddy-intl.json"]
        self.assertTrue(result["skipped"])
        self.assertFalse(result["ok"])
        self.assertEqual(result, again)
        post.assert_not_called()

    def test_international_travel_never_calls_domestic_activity(self):
        with patch.object(travel, "_request") as request:
            result = travel.run_cycle(["workbuddy-intl.json"])
        self.assertEqual(result["results"]["workbuddy-intl.json"]["action"], "skip")
        request.assert_not_called()


class LoginTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.stack.enter_context(patch.object(login_account, "BASE_DIR", self.root))
        (self.root / "workbuddy-gateway.exe").write_bytes(b"not executed")

    def fake_login(self, command, cwd, **kwargs):
        self.assertIn("-intl", command)
        output = Path(command[command.index("-auth") + 1])
        self.assertNotEqual(output.parent.name, "auths")
        output.write_text(json.dumps(credential()), encoding="utf-8")
        return subprocess.CompletedProcess(command, 0)

    def test_login_publishes_complete_unique_credentials_to_pool(self):
        self.write("auths/workbuddy.json", credential("cn"))
        before = (self.root / "auths/workbuddy.json").read_bytes()
        with patch.object(login_account, "run_gateway_login", side_effect=self.fake_login):
            first = login_account.login_account()
            second = login_account.login_account()
        self.assertNotEqual(first, second)
        self.assertEqual(first.parent, self.root / "pool")
        self.assertEqual(account_site.load_credential(first)["edition"], "intl")
        self.assertEqual((self.root / "auths/workbuddy.json").read_bytes(), before)
        self.assertEqual(list(self.root.glob(".login-*")), [])

    def test_timeout_returning_exit_zero_does_not_publish_account(self):
        with patch.object(login_account, "run_gateway_login", return_value=subprocess.CompletedProcess([], 0)):
            with self.assertRaises(RuntimeError): login_account.login_account()
        self.assertEqual(list((self.root / "pool").iterdir()), [])

    def test_wrong_station_is_rejected_before_publication(self):
        def wrong(command, cwd, **kwargs):
            Path(command[-1]).write_text(json.dumps(credential("cn")))
            return subprocess.CompletedProcess(command, 0)
        with patch.object(login_account, "run_gateway_login", side_effect=wrong):
            with self.assertRaises(ValueError): login_account.login_account()
        self.assertEqual(list((self.root / "pool").iterdir()), [])

    def test_dry_run_never_starts_login_or_creates_files(self):
        before = {p.name for p in self.root.iterdir()}
        with patch.object(login_account, "run_gateway_login") as run, patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(login_account.main(["--dry-run"]), 0)
            run.assert_not_called()
        self.assertEqual(before, {p.name for p in self.root.iterdir()})

    def test_same_uid_station_and_workspace_cannot_be_added_twice(self):
        data = credential()
        data["account"]["uid"] = "fake-same-uid"
        self.write("auths/workbuddy-existing.json", data)
        def repeat(command, cwd, **kwargs):
            Path(command[-1]).write_text(json.dumps(data))
            return subprocess.CompletedProcess(command, 0)
        with patch.object(login_account, "run_gateway_login", side_effect=repeat):
            with self.assertRaises(login_account.DuplicateAccountError):
                login_account.login_account()
        self.assertEqual(list((self.root / "pool").iterdir()), [])
        self.assertEqual(self.read("auths/workbuddy-existing.json"), data)

    def test_expired_duplicate_can_be_reauthorized_in_place(self):
        old = credential(); old['account']['uid']='same';old['auth']['expiresAt']=1
        self.write('pool/workbuddy-existing.json',old)
        def renewed(command,cwd,**kwargs):
            updated=credential();updated['account']['uid']='same'
            Path(command[-1]).write_text(json.dumps(updated))
            return subprocess.CompletedProcess(command,0)
        with patch.object(login_account,'run_gateway_login',side_effect=renewed):
            target=login_account.login_account()
        self.assertEqual(target.name,'workbuddy-existing.json')
        self.assertGreater(self.read('pool/workbuddy-existing.json')['auth']['expiresAt'],1)

    def test_same_uid_in_different_workspace_is_a_different_identity(self):
        first, second = credential(), credential()
        first["account"].update(uid="same", enterpriseId="workspace-a")
        second["account"].update(uid="same", enterpriseId="workspace-b")
        self.assertNotEqual(account_site.account_identity(first), account_site.account_identity(second))

    def test_distinct_uids_with_same_display_name_are_not_duplicates(self):
        first, second = credential(), credential()
        first["account"]["uid"] = "uid-a"
        second["account"]["uid"] = "uid-b"
        self.write("auths/workbuddy-existing.json", first)
        self.assertIsNone(account_site.find_existing_account(self.root, second))


class BrowserLoginTests(unittest.TestCase):
    def process(self, output):
        class Process:
            stdout = io.StringIO(output)
            def __enter__(self): return self
            def __exit__(self, *_): self.stdout.close()
            def wait(self): return 0
        return Process()

    def test_opens_original_intl_url_once_without_qr_scan_prompt(self):
        url = "https://www.workbuddy.ai/login?state=test-only&redirect_uri=preserve%2Fexact"
        output = "请使用 微信 或 企业微信 扫描二维码\n▀▄█▀\n" + url + "\n" + url + "\n"
        with patch.object(login_account.subprocess, "Popen", return_value=self.process(output)), \
                patch.object(login_account.webbrowser, "open", return_value=True) as browser, \
                patch("sys.stdout", new_callable=io.StringIO) as console:
            result = login_account.run_gateway_login(["fake", "login", "-intl"], ".", "intl")
        browser.assert_called_once_with(url, new=2)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn("请使用 微信", console.getvalue())
        self.assertNotIn("▀", console.getvalue())

    def test_browser_failure_keeps_manual_login_link(self):
        url = "https://www.workbuddy.ai/login?state=test-only"
        with patch.object(login_account.subprocess, "Popen", return_value=self.process(url + "\n")), \
                patch.object(login_account.webbrowser, "open", side_effect=OSError("no browser")), \
                patch("sys.stdout", new_callable=io.StringIO) as console:
            login_account.run_gateway_login(["fake"], ".", "intl")
        self.assertIn(url, console.getvalue())
        self.assertIn("复制", console.getvalue())

    def test_no_browser_option_does_not_open_link(self):
        with patch.object(login_account.subprocess, "Popen", return_value=self.process("https://www.workbuddy.ai/login?state=fake\n")), \
                patch.object(login_account.webbrowser, "open") as browser, \
                patch("sys.stdout", new_callable=io.StringIO):
            login_account.run_gateway_login(["fake"], ".", "intl", open_browser=False)
        browser.assert_not_called()

    def test_unrelated_or_deceptive_hosts_never_open(self):
        for url in ("https://www.codebuddy.cn/login?state=fake", "https://www.workbuddy.ai.evil.example/login",
                    "https://www.workbuddy.ai@evil.example/login", "https://www.workbuddy.ai:8443/login"):
            self.assertIsNone(login_account.international_login_url(url))

    def test_domestic_login_still_uses_original_interactive_console(self):
        with patch.object(login_account.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run, \
                patch.object(login_account.webbrowser, "open") as browser:
            login_account.run_gateway_login(["fake", "login"], ".", "cn")
        run.assert_called_once_with(["fake", "login"], cwd=".")
        browser.assert_not_called()


class MixedStationTests(TemporaryState):
    def test_duplicate_credential_is_marked_and_missing_used_is_computed(self):
        data = credential()
        data["account"]["uid"] = "same-account"
        self.write("auths/workbuddy-first.json", data)
        self.write("pool/workbuddy-second.json", data)
        self.write("workbuddy-status.json", {"accounts": [{"path": "workbuddy-first.json",
            "quotaKnown": True, "quotaTotal": 1100, "quotaRemaining": 1100, "state": "active"}]})
        with patch.object(dashboard, "check_gateway", return_value={"status": "healthy"}):
            result = dashboard.build_data()
        by_file = {Path(a["path"]).name: a for a in result["accounts"]}
        self.assertEqual(by_file["workbuddy-first.json"]["quotaUsed"], 0)
        self.assertEqual(by_file["workbuddy-second.json"]["duplicateOf"], "workbuddy-first.json")
        self.assertNotIn("same-account", json.dumps(result))

    def test_unknown_quota_stays_unknown_instead_of_nan_or_zero(self):
        account = dashboard.normalize_quota({"quotaKnown": False, "quotaTotal": None,
            "quotaRemaining": None, "quotaUsed": float('nan')})
        self.assertIsNone(account["quotaUsed"])
        self.assertIsNone(account["quotaRemaining"])

    def test_new_international_account_displays_without_quota_cache(self):
        self.write("pool/workbuddy-intl.json", credential())
        with patch.object(dashboard, "check_gateway", return_value={"status": "down"}):
            data = dashboard.build_data()
        self.assertEqual(data["accounts"][0]["edition"], "intl")
        self.assertEqual(data["schedule"]["accountSites"]["workbuddy-intl.json"], "intl")
        self.assertNotIn("fake-international-access", json.dumps(data))

    def run_schedule(self, cache, quotas=None):
        with patch.object(credit_expiry, "refresh_cache", return_value=cache), \
                patch.object(credit_expiry, "refresh_quota_cache", return_value=quotas or {}), \
                patch.object(checkin, "run_daily"), patch.object(travel, "run_cycle"), patch.object(scheduler, "log"):
            scheduler.plan_once()
        return self.read("scheduler-state.json")

    def test_global_earliest_account_wins_regardless_of_station(self):
        self.write("auths/workbuddy-cn.json", credential("cn"))
        self.write("pool/workbuddy-intl.json", credential())
        self.write("accounts.json", {"activeCount": 1, "accounts": []})
        now = int(time.time() * 1000)
        cache = {"workbuddy-cn.json": {"tranches": [{"rid": "cn", "expiry_ms": now + 86400000, "remain": 10}]},
                 "workbuddy-intl.json": {"tranches": [{"rid": "intl", "expiry_ms": now + 3600000, "remain": 0.5}]}}
        quotas = {"workbuddy-intl.json": {"checkedAt": int(time.time()), "remaining": 0.5}}
        result = self.run_schedule(cache, quotas)
        self.assertEqual(result["active"], ["workbuddy-intl.json"])
        self.assertEqual(result["parked"], ["workbuddy-cn.json"])

    def test_no_expiry_information_still_respects_active_count(self):
        self.write("auths/workbuddy-cn.json", credential("cn"))
        self.write("pool/workbuddy-intl.json", credential())
        self.write("accounts.json", {"activeCount": 1, "accounts": []})
        result = self.run_schedule({})
        self.assertEqual(result["active"], ["workbuddy-cn.json"])


if __name__ == "__main__":
    unittest.main()
