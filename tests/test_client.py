"""Offline SDK tests against a local fake HTTP server (no MVPP deployment needed)."""
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from umanaged_agents import Client, APIStatusError, TransportError

LOG = []
SCRIPT = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _body(self):
        n = int(self.headers.get("content-length") or 0)
        return self.rfile.read(n) if n else b""

    def _send(self, status, obj, headers=None):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("request-id", "req_test")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        body = self._body()
        LOG.append((method, self.path, dict(self.headers), body))
        key = (method, self.path.split("?")[0])
        plan = SCRIPT.get(key)
        if callable(plan):
            return plan(self, body)
        if isinstance(plan, list) and plan:
            status, obj = plan.pop(0)
            return self._send(status, obj, {"retry-after": "0"} if status == 429 else None)
        self._send(404, {"type": "error", "error": {"type": "not_found_error", "code": "RESOURCE_NOT_FOUND", "message": "x"}, "request_id": "req_test"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")


def err(code, status):
    return (status, {"type": "error", "error": {"type": "api_error", "code": code, "message": "m"}, "request_id": "req_e"})


class ClientConfigurationTest(unittest.TestCase):
    def test_api_key_and_endpoint_precedence(self):
        with patch.dict(os.environ, {"MANAGED_AGENTS_API_KEY": "fixture-only", "MANAGED_AGENTS_API_URL": "https://new.example/"}, clear=True):
            self.assertEqual(Client()._transport.host, "new.example")
            self.assertEqual(Client()._transport.scheme, "https")
            self.assertEqual(Client()._transport.prefix, "")
            os.environ["MVPP_API_URL"] = "https://legacy.example"
            os.environ["MVPP_API_KEY"] = "legacy-key"
            self.assertEqual(Client()._transport.host, "new.example")
            self.assertEqual(Client()._transport.api_key, "fixture-only")
            self.assertEqual(Client(base_url="https://custom.example")._transport.host, "custom.example")
            self.assertEqual(Client(api_key="explicit")._transport.api_key, "explicit")
            os.environ["MANAGED_AGENTS_API_URL"] = ""
            os.environ["MANAGED_AGENTS_API_KEY"] = ""
            self.assertEqual(Client()._transport.host, "legacy.example")
            self.assertEqual(Client()._transport.api_key, "legacy-key")

    def test_legacy_variables_only(self):
        with patch.dict(os.environ, {"MVPP_API_KEY": "legacy", "MVPP_API_URL": "http://127.0.0.1:9"}, clear=True):
            transport = Client()._transport
            self.assertEqual((transport.scheme, transport.host, transport.port, transport.api_key), ("http", "127.0.0.1", 9, "legacy"))

    def test_no_built_in_address(self):
        for env in ({"MANAGED_AGENTS_API_KEY": "k"}, {"MANAGED_AGENTS_API_KEY": "k", "MANAGED_AGENTS_API_URL": "", "MVPP_API_URL": ""}):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError) as cm:
                    Client()
                self.assertEqual(str(cm.exception), "base_url is required (or MANAGED_AGENTS_API_URL)")
        with patch.dict(os.environ, {"MANAGED_AGENTS_API_KEY": "secret-key-value"}, clear=True):
            with self.assertRaises(ValueError) as cm:
                Client(base_url="ftp://bad.example")
            self.assertNotIn("secret-key-value", str(cm.exception))

    def test_missing_key(self):
        for env in ({}, {"MANAGED_AGENTS_API_KEY": "", "MVPP_API_KEY": ""}):
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, r"^api_key is required \(or MANAGED_AGENTS_API_KEY\)$"):
                    Client(base_url="https://x.example")

    def test_ca_file_precedence(self):
        import ssl
        from umanaged_agents import _client

        seen = []
        real = ssl.create_default_context

        def capture(*args, cafile=None, **kwargs):
            seen.append(cafile)
            return real()

        with patch.object(_client._ssl, "create_default_context", capture):
            with patch.dict(os.environ, {"MANAGED_AGENTS_CA_FILE": "/ca/new.pem", "MVPP_CA_FILE": "/ca/old.pem"}, clear=True):
                Client(api_key="k", base_url="https://x.example")
                Client(api_key="k", base_url="https://x.example", ca_file="/ca/arg.pem")
            with patch.dict(os.environ, {"MANAGED_AGENTS_CA_FILE": "", "MVPP_CA_FILE": "/ca/old.pem"}, clear=True):
                Client(api_key="k", base_url="https://x.example")
        self.assertEqual(seen, ["/ca/new.pem", "/ca/arg.pem", "/ca/old.pem"])


class SdkTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k-test", base_url="http://127.0.0.1:%d" % cls.server.server_port, timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        LOG.clear()
        SCRIPT.clear()

    def test_headers_and_models(self):
        SCRIPT[("GET", "/v1/models")] = [(200, {"data": [{"id": "m", "display_name": "M"}]})]
        models = self.client.models.list()
        self.assertEqual(models.data[0].id, "m")
        self.assertEqual(LOG[0][2]["x-api-key"], "k-test")
        self.assertNotIn("Authorization", LOG[0][2])

    def test_models_include_unavailable(self):
        # #646: closed catalog models only on request; the new model fields come through as attributes.
        SCRIPT[("GET", "/v1/models")] = [(200, {"data": [{"id": "m", "display_name": "M", "provider": "DeepSeek", "tool_call": "unknown", "available": True}]}), (200, {"data": []})]
        models = self.client.models.list()
        self.assertEqual((models.data[0].provider, models.data[0].tool_call), ("DeepSeek", "unknown"))
        self.client.models.list(include_unavailable=True)
        self.assertEqual([l[1] for l in LOG], ["/v1/models", "/v1/models?include_unavailable=true"])

    def test_read_retries_and_error_fields(self):
        SCRIPT[("GET", "/v1/sessions/s1")] = [err("SERVICE_UNAVAILABLE", 503), (200, {"id": "s1", "status": "idle"})]
        self.assertEqual(self.client.sessions.retrieve("s1").status, "idle")
        self.assertEqual(len(LOG), 2)
        SCRIPT[("GET", "/v1/sessions/s2")] = [err("RESOURCE_NOT_FOUND", 404)]
        with self.assertRaises(APIStatusError) as cm:
            self.client.sessions.retrieve("s2")
        self.assertEqual(cm.exception.status_code, 404)
        self.assertEqual(cm.exception.code, "RESOURCE_NOT_FOUND")
        self.assertEqual(cm.exception.request_id, "req_test")
        self.assertEqual(cm.exception.body["error"]["code"], "RESOURCE_NOT_FOUND")

    def test_observability_read(self):
        SCRIPT[("GET", "/v1/sessions/s%2F1/observability")] = [err("SERVICE_UNAVAILABLE", 503), (200, {"type": "session_observability", "version": 1, "session_id": "s/1", "inputs": [{"outcome": "completed"}]})]
        obs = self.client.sessions.observability("s/1")
        self.assertEqual(obs.type, "session_observability")
        self.assertEqual(obs.inputs[0].outcome, "completed")
        self.assertEqual([(l[0], l[1]) for l in LOG], [("GET", "/v1/sessions/s%2F1/observability")] * 2, "read retried; id path-escaped; no query")
        SCRIPT[("GET", "/v1/sessions/other/observability")] = [err("RESOURCE_NOT_FOUND", 404)]
        with self.assertRaises(APIStatusError) as cm:
            self.client.sessions.observability("other")
        self.assertEqual(cm.exception.status_code, 404)

    def test_write_retry_only_with_key(self):
        SCRIPT[("POST", "/v1/agents/a1")] = [err("SERVICE_UNAVAILABLE", 503), (200, {"id": "a1", "version": 2})]
        with self.assertRaises(APIStatusError):
            self.client.agents.update("a1", system="x")
        self.assertEqual(len(LOG), 1, "unkeyed write is never retried")
        LOG.clear()
        SCRIPT[("POST", "/v1/sessions/s1/events")] = [err("CAPACITY_EXCEEDED", 429), (200, {"data": [{"id": "e1", "type": "user.message", "processed_at": None}]})]
        r = self.client.sessions.events.send("s1", events=[{"type": "user.message", "content": [{"type": "text", "text": "hi"}]}], extra_headers={"Idempotency-Key": "k1"})
        self.assertEqual(r.data[0].id, "e1")
        self.assertEqual([l[2]["Idempotency-Key"] for l in LOG], ["k1", "k1"])
        self.assertEqual(LOG[0][3], LOG[1][3], "same body on retry")

    def test_update_null_clears_and_omitted_keeps(self):
        SCRIPT[("POST", "/v1/agents/a1")] = [(200, {"id": "a1", "version": 3})]
        self.client.agents.update("a1", version=2, description=None)
        self.assertEqual(json.loads(LOG[0][3]), {"version": 2, "description": None})

    def test_pagination_iterates(self):
        SCRIPT[("GET", "/v1/agents")] = [(200, {"data": [{"id": "a"}], "next_page": "p2"}), (200, {"data": [{"id": "b"}], "next_page": None})]
        page = self.client.agents.list(limit=1)
        self.assertEqual([a.id for a in page.data], ["a"])
        self.assertEqual([a.id for a in page], ["a", "b"])
        self.assertIn("page=p2", LOG[1][1])
        SCRIPT[("GET", "/v1/files")] = [(200, {"data": [{"id": "f1"}], "has_more": True, "first_id": "f1", "last_id": "f1"}), (200, {"data": [{"id": "f2"}], "has_more": False, "first_id": "f2", "last_id": "f2"})]
        self.assertEqual([f.id for f in self.client.files.list(scope_id="s1")], ["f1", "f2"])
        self.assertIn("after_id=f1", LOG[-1][1])
        SCRIPT[("GET", "/v1/sessions/s1/events")] = [(200, {"data": [], "next_page": None})]
        list(self.client.sessions.events.list("s1", types=["user.message", "agent.message"]))
        self.assertIn("types=user.message&types=agent.message", LOG[-1][1])

    def test_upload_multipart(self):
        SCRIPT[("POST", "/v1/files")] = [(200, {"id": "f1", "type": "file"})]
        self.client.files.upload(file=("a.csv", b"x,y\n1,2\n"), expires_in_seconds=3600, extra_headers={"Idempotency-Key": "u1"})
        body, headers = LOG[0][3], LOG[0][2]
        self.assertTrue(headers["content-type"].startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="expires_in_seconds"\r\n\r\n3600', body)
        self.assertIn(b'name="file"; filename="a.csv"', body)

    def test_download(self):
        def send(h, body):
            h.send_response(200)
            h.send_header("content-type", "text/markdown")
            h.send_header("content-length", "3")
            h.end_headers()
            h.wfile.write(b"abc")

        SCRIPT[("GET", "/v1/files/f1/content")] = send
        self.assertEqual(self.client.files.download("f1").read(), b"abc")

    def test_stream_buffers_and_close(self):
        def stream(h, body):
            h.send_response(200)
            h.send_header("content-type", "text/event-stream")
            h.end_headers()
            h.wfile.write(b": connected\n\n")
            h.wfile.write(b'event: agent.message\ndata: {"id":"e1","type":"agent.message","processed_at":"t"}\n\n')
            h.wfile.write(b": heartbeat\n\n")
            h.wfile.write(b'event: session.status_idle\ndata: {"id":"e2","type":"session.status_idle","processed_at":"t"}\n\n')
            h.wfile.flush()
            time.sleep(0.3)
            h.close_connection = True

        SCRIPT[("GET", "/v1/sessions/s1/events/stream")] = stream
        with self.client.sessions.events.stream("s1") as live:
            got = [e.id for e in live]
        self.assertEqual(got, ["e1", "e2"])
        self.assertEqual(LOG[0][2]["accept"], "text/event-stream")
        SCRIPT[("GET", "/v1/sessions/s9/events/stream")] = [err("RESOURCE_NOT_FOUND", 404)]
        with self.assertRaises(APIStatusError):
            with self.client.sessions.events.stream("s9"):
                pass

    def test_transport_error(self):
        c = Client(api_key="k", base_url="http://127.0.0.1:9", max_retries=0, timeout=1)
        with self.assertRaises(TransportError):
            c.models.list()


if __name__ == "__main__":
    unittest.main()
