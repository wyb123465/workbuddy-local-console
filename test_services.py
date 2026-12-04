"""Service lifecycle tests use fake backends; native tests own only a dummy child."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import dashboard
import service_manager as services


class FakeProcesses:
    def __init__(self):
        self.processes, self.commands, self.owners = {}, {}, {}
        self.next_pid = 100
        self.started, self.stopped = [], []

    def info(self, pid):
        return self.processes.get(pid)

    def arguments(self, pid):
        return self.commands.get(pid, [])

    def port_owner(self, port):
        return self.owners.get(port)

    def ready(self, port):
        return port in self.owners

    def start(self, command, cwd, log_path):
        self.next_pid += 1
        pid = self.next_pid
        info = {"pid": pid, "created": pid * 10, "executable": services.canonical(command[0])}
        self.processes[pid], self.commands[pid] = info, command
        name = "gateway" if Path(command[0]).name == "workbuddy-gateway.exe" else Path(command[-1]).stem
        if name in services.SERVICES and services.SERVICES[name]["port"]:
            self.owners[services.SERVICES[name]["port"]] = pid
        Path(log_path).touch()
        self.started.append(name)
        return info

    def stop(self, expected):
        if not services.same_process(self.info(expected["pid"]), expected):
            raise services.ServiceError("process changed")
        self.stopped.append(expected["pid"])
        self.processes.pop(expected["pid"], None)
        self.owners = {port: pid for port, pid in self.owners.items() if pid != expected["pid"]}


class ManagerFixture(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        (self.root / "apikey.txt").write_text("test-only-super-secret")
        (self.root / "workbuddy-gateway.exe").write_bytes(b"fake, never executed")
        self.backend = FakeProcesses()
        self.manager = services.ServiceManager(self.root, self.backend)


class ManagerTests(ManagerFixture):

    def test_start_all_and_repeated_start_do_not_duplicate(self):
        self.manager.control("start", "all")
        self.manager.control("start", "all")
        self.assertEqual(self.backend.started, ["dashboard", "scheduler", "gateway"])
        self.assertTrue(all(item["managed"] for item in self.manager.status()["services"]))

    def test_registry_and_status_never_store_gateway_key_or_commands(self):
        self.manager.control("start", "gateway")
        serialized = self.manager.state_path.read_text() + json.dumps(self.manager.status())
        self.assertNotIn("test-only-super-secret", serialized)
        self.assertNotIn("-api-key", serialized)

    def test_stop_all_orders_dashboard_last(self):
        self.manager.control("start", "all")
        state = self.manager.read()["services"]
        self.manager.control("stop", "all")
        self.assertEqual(self.backend.stopped, [state[name]["pid"] for name in ("scheduler", "gateway", "dashboard")])
        self.assertEqual(self.manager.read()["services"], {})

    def test_restart_replaces_only_selected_service(self):
        self.manager.control("start", "all")
        old = self.manager.read()["services"]
        self.manager.control("restart", "gateway")
        new = self.manager.read()["services"]
        self.assertEqual(old["scheduler"]["pid"], new["scheduler"]["pid"])
        self.assertNotEqual(old["gateway"]["pid"], new["gateway"]["pid"])

    def test_reused_pid_is_never_stopped(self):
        self.manager.control("start", "gateway")
        record = self.manager.read()["services"]["gateway"]
        self.backend.processes[record["pid"]] = dict(record, created=999999)
        result = self.manager.control("stop", "gateway")
        self.assertIn("身份", result["lastError"])
        self.assertEqual(self.backend.stopped, [])

    def test_foreign_port_is_not_adopted_or_stopped(self):
        info = {"pid": 55, "created": 10, "executable": services.canonical(self.root / "foreign.exe")}
        self.backend.processes[55] = info
        self.backend.owners[8317] = 55
        result = self.manager.control("start", "gateway")
        self.assertIn("其他程序", result["lastError"])
        self.manager.control("stop", "gateway")
        self.assertEqual(self.backend.stopped, [])

    def test_existing_project_dashboard_can_be_adopted(self):
        self.backend.start([self.manager.python(), "-u", str(self.root / "dashboard.py")], str(self.root), str(self.manager.logs / "old.log"))
        self.manager.control("start", "dashboard")
        self.assertTrue(self.manager.read()["services"]["dashboard"]["adopted"])
        self.assertEqual(self.backend.started, ["dashboard"])

    def test_other_folder_dashboard_cannot_be_adopted(self):
        self.backend.start([self.manager.python(), "-u", str(self.root / "other/dashboard.py")], str(self.root), str(self.manager.logs / "old.log"))
        result = self.manager.control("start", "dashboard")
        self.assertTrue(result["lastError"])
        self.assertFalse(self.manager.read()["services"]["dashboard"].get("pid"))

    def test_missing_key_error_does_not_break_other_services_or_stop(self):
        (self.root / "apikey.txt").unlink()
        result = self.manager.control("start", "all")
        self.assertIn("密钥", result["lastError"])
        self.assertIn("dashboard", self.manager.read()["services"])
        self.manager.control("stop", "all")  # An error-only record has no PID.

    def test_concurrent_starts_are_serialized(self):
        results = []
        threads = [threading.Thread(target=lambda: results.append(self.manager.control("start", "gateway"))) for _ in range(5)]
        for thread in threads: thread.start()
        for thread in threads: thread.join(timeout=5)
        self.assertEqual(len(results), 5)
        self.assertEqual(self.backend.started, ["gateway"])

    def test_logs_are_bounded_redacted_and_path_whitelisted(self):
        text = "line\n" * 500 + 'Bearer abc-secret accessToken="token-secret" test-only-super-secret'
        (self.manager.logs / services.LOGS["gateway"]).write_text(text)
        output = self.manager.log_tail("gateway")["text"]
        self.assertLessEqual(len(output.splitlines()), 200)
        for secret in ("abc-secret", "token-secret", "test-only-super-secret"):
            self.assertNotIn(secret, output)
        with self.assertRaises(services.ServiceError): self.manager.log_tail("../apikey.txt")

    def test_invalid_action_cannot_execute_arbitrary_command(self):
        with self.assertRaises(services.ServiceError): self.manager.control("start", "cmd.exe")
        with self.assertRaises(services.ServiceError): self.manager.dispatch("execute", "all")
        self.assertEqual(self.backend.started, [])


class ServiceAPITests(ManagerFixture):
    def setUp(self):
        super().setUp()
        self.old_base = dashboard.BASE_DIR
        dashboard.BASE_DIR = str(self.root)
        self.addCleanup(setattr, dashboard, "BASE_DIR", self.old_base)
        self.factory = patch.object(dashboard, "ServiceManager", return_value=self.manager)
        self.factory.start()
        self.addCleanup(self.factory.stop)
        self.server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, payload=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(method, path, json.dumps(payload) if payload is not None else None,
                               headers or {"Content-Type": "application/json", "X-WorkBuddy-Control": "1"})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_api_same_origin_can_start_gateway(self):
        status, data = self.request("POST", "/api/services/action", {"action": "start", "service": "gateway"})
        self.assertEqual(status, 200)
        self.assertEqual(self.backend.started, ["gateway"])
        self.assertNotIn("test-only-super-secret", json.dumps(data))

    def test_api_cross_origin_and_missing_control_header_are_rejected(self):
        for headers in ({"Content-Type": "application/json"},
                        {"Content-Type": "application/json", "X-WorkBuddy-Control": "1", "Origin": "https://evil.invalid"}):
            status, _ = self.request("POST", "/api/services/action", {"action": "stop", "service": "all"}, headers)
            self.assertEqual(status, 403)
        self.assertEqual(self.backend.started, [])
        self.assertEqual(self.backend.stopped, [])

    def test_api_untrusted_host_cannot_read_logs(self):
        status, _ = self.request("GET", "/api/services/logs?service=manager", headers={"Host": "evil.invalid"})
        self.assertEqual(status, 403)

    def test_api_log_path_traversal_is_rejected(self):
        status, _ = self.request("GET", "/api/services/logs?service=../apikey.txt")
        self.assertEqual(status, 400)

    def test_api_dashboard_restart_dispatches_worker_instead_of_stopping_handler(self):
        with patch.object(self.manager, "dispatch") as dispatch:
            status, data = self.request("POST", "/api/services/action", {"action": "restart", "service": "dashboard"})
        self.assertEqual(status, 202)
        self.assertTrue(data["restarting"])
        dispatch.assert_called_once_with("restart", "dashboard")


@unittest.skipUnless(os.name == "nt", "Windows native process identity test")
class NativeProcessTests(unittest.TestCase):
    def test_only_owned_dummy_process_can_be_stopped(self):
        backend = services.WindowsProcesses()
        with tempfile.TemporaryDirectory() as directory:
            info = backend.start([sys.executable, "-u", "-c", "import time; time.sleep(30)"], directory, str(Path(directory) / "dummy.log"))
            try:
                with self.assertRaises(services.ServiceError): backend.stop(dict(info, created=info["created"] + 1))
                self.assertIsNotNone(backend.info(info["pid"]))
            finally:
                backend.stop(info)
            self.assertIsNone(backend.info(info["pid"]))


if __name__ == "__main__":
    unittest.main()
