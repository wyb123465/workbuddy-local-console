"""Offline regressions. All writes use temporary directories and fake accounts."""
import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import checkin
import credit_expiry
import dashboard
import scheduler
import state_store
import travel


class TemporaryState(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        (self.root / "auths").mkdir()
        (self.root / "pool").mkdir()
        for module in (checkin, credit_expiry, dashboard, scheduler, travel):
            self.stack.enter_context(patch.object(module, "BASE_DIR", str(self.root)))
        for module, names in (
            (checkin, {"STATE_PATH": "checkin-state.json"}),
            (travel, {"STATE_PATH": "travel-state.json"}),
            (credit_expiry, {"CACHE_PATH": "expiry-cache.json", "QUOTA_CACHE_PATH": "quota-cache.json"}),
            (scheduler, {"AUTH_DIR": "auths", "POOL_DIR": "pool", "CONFIG_PATH": "accounts.json",
                         "STATUS_PATH": "workbuddy-status.json", "STATE_PATH": "scheduler-state.json"}),
        ):
            for key, value in names.items():
                self.stack.enter_context(patch.object(module, key, str(self.root / value)))

    def write(self, name, data):
        state_store.atomic_json(self.root / name, data)

    def read(self, name):
        return json.loads((self.root / name).read_text(encoding="utf-8"))

    def credential(self, name="workbuddy.json", directory="auths"):
        path = self.root / directory / name
        path.write_text(json.dumps({"auth": {"accessToken": "fake-token"}, "edition": "cn"}))
        return str(path)


class ExpiryTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.credential()
        self.previous = {"expires": "2027-01-01", "checkedAt": 0, "source": "upstream",
                         "tranches": [{"rid": "old", "expiry": "2027-01-01", "remain": 5}]}
        self.write("expiry-cache.json", {"workbuddy.json": self.previous})

    def test_failure_preserves_old_tranches_and_success_time(self):
        with patch.object(credit_expiry, "_fetch_tranches", return_value=None):
            entry = credit_expiry.refresh_cache(["workbuddy.json"])["workbuddy.json"]
        self.assertEqual(entry["tranches"], self.previous["tranches"])
        self.assertEqual(entry["checkedAt"], 0)
        self.assertEqual(entry["source"], "stale-cache")
        self.assertGreater(entry["lastAttemptAt"], 0)

    def test_exception_preserves_old_tranches(self):
        with patch.object(credit_expiry, "_fetch_tranches", side_effect=TimeoutError):
            entry = credit_expiry.refresh_cache(["workbuddy.json"])["workbuddy.json"]
        self.assertEqual(entry["tranches"], self.previous["tranches"])

    def test_successfully_empty_response_clears_old_balance(self):
        with patch.object(credit_expiry, "_fetch_tranches", return_value=[]):
            entry = credit_expiry.refresh_cache(["workbuddy.json"])["workbuddy.json"]
        self.assertEqual(entry["tranches"], [])
        self.assertIsNone(entry["expires"])
        self.assertEqual(entry["source"], "upstream")

    def test_preserves_millisecond_precision(self):
        timestamp = int(time.time() * 1000) + 86400000 + 123
        with patch.object(credit_expiry, "_fetch_tranches", return_value=[
                {"rid": "new", "expiry_ms": timestamp, "remain": 4}]):
            entry = credit_expiry.refresh_cache(["workbuddy.json"])["workbuddy.json"]
        self.assertEqual(entry["tranches"][0]["expiry_ms"], timestamp)

    def test_failure_retry_is_throttled(self):
        with patch.object(credit_expiry, "_fetch_tranches", return_value=None) as fetch:
            credit_expiry.refresh_cache(["workbuddy.json"])
            credit_expiry.refresh_cache(["workbuddy.json"])
        self.assertEqual(fetch.call_count, 1)

    def test_active_account_refreshes_before_parked_ttl(self):
        self.previous["checkedAt"] = int(time.time()) - 600
        self.write("expiry-cache.json", {"workbuddy.json": self.previous})
        with patch.object(credit_expiry, "_fetch_tranches", return_value=[]) as fetch:
            credit_expiry.refresh_cache(["workbuddy.json"])
            fetch.assert_not_called()
            credit_expiry.refresh_cache(["workbuddy.json"], active={"workbuddy.json"})
            fetch.assert_called_once()

    def test_business_failure_does_not_become_zero_quota(self):
        with patch.object(credit_expiry, "_post", return_value={"code": 401, "data": {}}):
            self.assertIsNone(credit_expiry.fetch_quota(self.credential()))
            self.assertIsNone(credit_expiry._fetch_tranches(self.credential()))

    def test_expired_packages_are_filtered_at_exact_time(self):
        now = int(time.time() * 1000)
        responses = [{"data": {"Packages": []}}, {"data": {"Accounts": [
            {"ResourceId": "expired", "CapacityRemain": 5, "DeductionEndTime": now - 1000},
            {"ResourceId": "valid", "CapacityRemain": 5, "DeductionEndTime": now + 60000}]}},
            {"data": {"Accounts": []}}]
        with patch.object(credit_expiry, "_post", side_effect=responses):
            result = credit_expiry._fetch_tranches(self.credential())
        self.assertEqual([p["rid"] for p in result], ["valid"])


class SchedulerTests(TemporaryState):
    def setUp(self):
        super().setUp()
        self.cache = {}
        self.quotas = {}
        self.stack.enter_context(patch.object(credit_expiry, "refresh_cache", side_effect=lambda *a, **k: self.cache))
        self.stack.enter_context(patch.object(credit_expiry, "refresh_quota_cache", side_effect=lambda *a, **k: self.quotas))
        self.stack.enter_context(patch.object(checkin, "run_daily", return_value={}))
        self.stack.enter_context(patch.object(travel, "run_cycle", return_value={}))
        self.stack.enter_context(patch.object(scheduler, "log"))

    def plan(self):
        scheduler.plan_once()
        return self.read("scheduler-state.json")

    def test_earlier_time_wins_over_alphabetic_name_on_same_day(self):
        self.credential("workbuddy-a.json")
        self.credential("workbuddy-b.json", "pool")
        tomorrow = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        early = int((tomorrow + timedelta(hours=9)).timestamp() * 1000)
        late = early + 3600000
        for name, timestamp in [("workbuddy-a.json", late), ("workbuddy-b.json", early)]:
            self.cache[name] = {"tranches": [{"rid": name, "remain": 5,
                "expiry": tomorrow.date().isoformat(), "expiry_ms": timestamp}]}
        result = self.plan()
        self.assertEqual(result["active"], ["workbuddy-b.json"])
        self.assertEqual(result["target"]["expiry_ms"], early)
        self.assertTrue((self.root / "pool/workbuddy-a.json").exists())

    def test_exhausted_parked_account_is_excluded_using_remaining_not_total(self):
        self.credential("workbuddy-a.json")
        self.credential("workbuddy-b.json", "pool")
        self.quotas["workbuddy-b.json"] = {"total": 100, "remaining": 0, "checkedAt": int(time.time())}
        self.assertEqual(self.plan()["active"], ["workbuddy-a.json"])

    def test_all_exhausted_accounts_do_not_get_reenabled_by_fallback(self):
        self.credential()
        self.quotas["workbuddy.json"] = {"total": 100, "remaining": 0, "checkedAt": int(time.time())}
        self.assertEqual(self.plan()["active"], [])

    def test_old_date_only_cache_is_still_accepted(self):
        self.credential()
        tomorrow = (datetime.now() + timedelta(days=1)).date().isoformat()
        self.cache["workbuddy.json"] = {"tranches": [{"rid": "old", "expiry": tomorrow, "remain": 5}]}
        self.assertEqual(self.plan()["active"], ["workbuddy.json"])

    def test_expired_manual_override_disables_account(self):
        self.credential()
        self.write("accounts.json", {"activeCount": 1, "accounts": [
            {"file": "workbuddy.json", "expires": "2000-01-01"}]})
        self.assertEqual(self.plan()["active"], [])

    def test_stale_gateway_snapshot_does_not_permanently_disable_account(self):
        self.credential()
        self.write("workbuddy-status.json", {"updatedAt": 1, "accounts": [
            {"path": "workbuddy.json", "state": "exhausted", "quotaKnown": True, "quotaRemaining": 0}]})
        self.assertEqual(self.plan()["active"], ["workbuddy.json"])

    def test_duplicate_credential_is_never_overwritten(self):
        self.credential()
        self.credential(directory="pool")
        (self.root / "pool/workbuddy.json").write_text('"preserve me"')
        with self.assertRaises(FileExistsError):
            scheduler.move_to("workbuddy.json", str(self.root / "pool"))
        self.assertEqual((self.root / "pool/workbuddy.json").read_text(), '"preserve me"')


class StateTests(TemporaryState):
    def test_bad_checkin_does_not_stop_other_accounts(self):
        self.credential("workbuddy-a.json")
        self.credential("workbuddy-b.json")
        with patch.object(checkin, "checkin", side_effect=[ValueError("bad account"), {"ok": True}]):
            result = checkin.run_daily(["workbuddy-a.json", "workbuddy-b.json"])
        self.assertFalse(result["results"]["workbuddy-a.json"]["ok"])
        self.assertTrue(result["results"]["workbuddy-b.json"]["ok"])

    def test_failed_checkin_waits_before_retrying(self):
        self.credential()
        with patch.object(checkin, "checkin", return_value={"ok": False}) as submit:
            checkin.run_daily(["workbuddy.json"])
            checkin.run_daily(["workbuddy.json"])
        submit.assert_called_once()

    def test_income_import_has_no_working_directory_or_output_side_effects(self):
        code = ('import os,sys; before=(os.getcwd(),sys.stdout,sys.stderr); '
                'import income; assert before==(os.getcwd(),sys.stdout,sys.stderr)')
        environment = dict(os.environ, PYTHONPATH=str(Path(__file__).parent))
        result = subprocess.run([sys.executable, "-c", code], cwd=self.root,
                                env=environment, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / "logs").exists())

    def test_atomic_write_failure_preserves_previous_file(self):
        self.write("state.json", {"valid": True})
        with self.assertRaises(TypeError):
            self.write("state.json", {"invalid": {1, 2}})
        self.assertEqual(self.read("state.json"), {"valid": True})
        self.assertEqual(list(self.root.glob("*.tmp")), [])

    def test_concurrent_transactions_do_not_lose_updates(self):
        self.write("counter.json", {"count": 0})
        errors = []
        def increment():
            try:
                for _ in range(10):
                    with state_store.file_lock(str(self.root / "counter.lock")):
                        counter = self.read("counter.json")
                        counter["count"] += 1
                        self.write("counter.json", counter)
            except Exception as error:
                errors.append(error)
        threads = [threading.Thread(target=increment) for _ in range(6)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=10)
        self.assertFalse(errors)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(self.read("counter.json")["count"], 60)

    def test_os_lock_excludes_other_process_and_releases(self):
        lock = str(self.root / "process.lock")
        code = ('import sys; from state_store import file_lock\n'
                'try:\n with file_lock(sys.argv[1], timeout=0): pass\n'
                'except TimeoutError: sys.exit(3)\n')
        def child():
            return subprocess.run([sys.executable, "-c", code, lock],
                cwd=Path(__file__).parent, capture_output=True, timeout=10).returncode
        with state_store.file_lock(lock):
            self.assertEqual(child(), 3)
        self.assertEqual(child(), 0)

    def test_parallel_checkins_submit_only_once(self):
        self.credential()
        outputs = []
        with patch.object(checkin, "checkin", return_value={"ok": True}) as submit:
            threads = [threading.Thread(target=lambda: outputs.append(checkin.run_daily(["workbuddy.json"]))) for _ in range(4)]
            for t in threads: t.start()
            for t in threads: t.join(timeout=5)
        self.assertEqual(len(outputs), 4)
        submit.assert_called_once()

    def test_parallel_travel_advances_only_once(self):
        self.credential()
        outputs = []
        with patch.object(travel, "_advance", return_value=("depart", "fake", 0)) as advance:
            threads = [threading.Thread(target=lambda: outputs.append(travel.run_cycle(["workbuddy.json"]))) for _ in range(4)]
            for t in threads: t.start()
            for t in threads: t.join(timeout=5)
        self.assertEqual(len(outputs), 4)
        advance.assert_called_once()

    def test_one_bad_credential_does_not_stop_other_travel_accounts(self):
        (self.root / "auths/workbuddy-a.json").write_text("not JSON")
        self.credential("workbuddy-b.json")
        with patch.object(travel, "_advance", return_value=("depart", "fake", 0)):
            result = travel.run_cycle(["workbuddy-a.json", "workbuddy-b.json"])
        self.assertEqual(result["results"]["workbuddy-a.json"]["action"], "error")
        self.assertEqual(result["results"]["workbuddy-b.json"]["action"], "depart")


class StreamingTests(TemporaryState):
    def request_proxy(self, path, payload, urlopen=None):
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=3)
        try:
            with patch.object(dashboard.urllib.request, "urlopen", side_effect=urlopen):
                connection.request("POST", path, json.dumps(payload), {"Content-Type": "application/json"})
                response = connection.getresponse()
                return response.status, response.read()
        finally:
            connection.close()
            server.shutdown()
            server.server_close()

    def test_calendar_invalid_date_is_rejected_without_writing(self):
        code, _ = self.request_proxy("/api/schedule", {"accounts": [
            {"file": "workbuddy.json", "expires": "2026-02-30"}]})
        self.assertEqual(code, 400)
        self.assertFalse((self.root / "accounts.json").exists())

    def test_valid_schedule_preserves_unsubmitted_accounts(self):
        self.write("accounts.json", {"accounts": [{"file": "workbuddy2.json", "expires": ""}]})
        code, _ = self.request_proxy("/api/schedule", {"activeCount": 2, "accounts": [
            {"file": "workbuddy.json", "expires": "2026-12-31"}]})
        self.assertEqual(code, 200)
        result = self.read("accounts.json")
        self.assertEqual(result["activeCount"], 2)
        self.assertEqual({a["file"] for a in result["accounts"]}, {"workbuddy.json", "workbuddy2.json"})

    def test_timeout_after_headers_does_not_append_second_http_response(self):
        class TimeoutUpstream:
            status = 200
            headers = {"Content-Type": "text/event-stream"}
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self, _): raise TimeoutError("fake timeout")
        (self.root / "apikey.txt").write_text("fake-key")
        code, body = self.request_proxy("/api/chat", {"model": "fake", "messages": [{}]},
                                       lambda *a, **k: TimeoutUpstream())
        self.assertEqual(code, 200)  # initial upstream status; stream is cut short
        self.assertNotIn(b"HTTP/1.1", body)
        self.assertNotIn(b"[DONE]", body)

    def test_real_http_first_event_arrives_before_upstream_finishes(self):
        release = threading.Event()
        class Upstream(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                try:
                    first = b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n'
                    self.wfile.write(f"{len(first):x}\r\n".encode() + first + b"\r\n")
                    self.wfile.flush()
                    release.wait(5)
                    last = b"data: [DONE]\n\n"
                    self.wfile.write(f"{len(last):x}\r\n".encode() + last + b"\r\n0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    pass
            def log_message(self, *_): pass
        upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        proxy = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        for server in (upstream, proxy):
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
        connection = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=2)
        try:
            with patch.object(dashboard, "GATEWAY", f"http://127.0.0.1:{upstream.server_port}"), \
                    patch.object(dashboard, "read_api_key", return_value="test-only"):
                payload = json.dumps({"model": "fake", "messages": [{"role": "user", "content": "test"}], "stream": True})
                connection.request("POST", "/api/chat", payload, {"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.read(1), b"d")
                self.assertFalse(release.is_set())
                release.set()
                self.assertIn(b"[DONE]", response.read())
        finally:
            release.set()
            connection.close()
            for server in (proxy, upstream):
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
