import http.client
import json
import tempfile
import threading
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch

import dashboard


class DashboardDataTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.base_dir = Path(self.temp_dir.name)
        self.old_base_dir = dashboard.BASE_DIR
        dashboard.BASE_DIR = str(self.base_dir)

        (self.base_dir / "apikey.txt").write_text(
            "test-dashboard-key\n", encoding="utf-8"
        )
        (self.base_dir / "workbuddy-status.json").write_text(
            json.dumps(
                {
                    "updatedAt": 1,
                    "accounts": [
                        {
                            "path": "workbuddy.json",
                            "modelStates": {
                                "hy3": {
                                    "costClass": "free",
                                    "observedAt": 1,
                                }
                            },
                        },
                        {
                            "path": "workbuddy2.json",
                            "modelStates": {
                                "hy3": {
                                    "costClass": "paid",
                                    "observedAt": 2,
                                }
                            },
                        },
                    ],
                    "models": [{"id": "hy3"}],
                }
            ),
            encoding="utf-8",
        )
        (self.base_dir / "wb-models-cache.json").write_text(
            json.dumps({"catalogs": {}}), encoding="utf-8"
        )

    def tearDown(self):
        dashboard.BASE_DIR = self.old_base_dir
        self.temp_dir.cleanup()

    @patch.object(dashboard, "check_gateway", return_value={"status": "healthy"})
    def test_build_data_does_not_expose_key_and_aggregates_model_states(
        self, _check_gateway
    ):
        data = dashboard.build_data()

        self.assertNotIn("apiKey", data)
        self.assertEqual(data["chatUrl"], "/api/chat")
        self.assertEqual(
            data["models"][0]["modelStates"]["workbuddy.json"]["costClass"],
            "free",
        )
        self.assertEqual(
            data["models"][0]["modelStates"]["workbuddy2.json"]["costClass"],
            "paid",
        )

    def test_read_api_key_uses_first_non_empty_line(self):
        (self.base_dir / "apikey.txt").write_text(
            "\n  test-key  \nignored\n", encoding="utf-8"
        )

        self.assertEqual(dashboard.read_api_key(), "test-key")

    def test_chat_proxy_keeps_key_server_side_and_streams_response(self):
        class FakeUpstream:
            status = 200
            headers = Message()

            def __init__(self):
                self.headers["Content-Type"] = "text/event-stream"
                self.chunks = [b"data: {\"ok\":true}\n\n", b"data: [DONE]\n\n"]

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _size):
                return self.chunks.pop(0) if self.chunks else b""

        seen = {}

        def fake_urlopen(request, timeout=None):
            seen["url"] = request.full_url
            seen["authorization"] = request.headers.get("Authorization")
            seen["body"] = request.data
            seen["timeout"] = timeout
            return FakeUpstream()

        server = dashboard.ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            payload = json.dumps(
                {
                    "model": "hy3",
                    "messages": [{"role": "user", "content": "hello"}],
                    "stream": True,
                }
            )
            connection = http.client.HTTPConnection(
                "127.0.0.1", server.server_port, timeout=5
            )
            with patch.object(dashboard.urllib.request, "urlopen", fake_urlopen):
                connection.request(
                    "POST",
                    "/api/chat",
                    body=payload,
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                body = response.read()
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        self.assertEqual(response.status, 200)
        self.assertIn(b"data: {\"ok\":true}", body)
        self.assertIn(b"data: [DONE]", body)
        self.assertEqual(seen["url"], "http://127.0.0.1:8317/v1/chat/completions")
        self.assertEqual(seen["authorization"], "Bearer test-dashboard-key")
        self.assertEqual(seen["timeout"], dashboard.UPSTREAM_TIMEOUT_SECONDS)


if __name__ == "__main__":
    unittest.main()
