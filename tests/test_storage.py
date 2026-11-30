"""Offline tests of the storage bindings, US3 import and export retry (#164, 1.0.0a6/a7) and Agent workspace_agents_md (#163).
Local fake server only."""
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from umanaged_agents import Client, APIStatusError

LOG = []


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        path, _, query = self.path.partition("?")
        LOG.append((method, path, query, self.headers.get("idempotency-key"), raw))
        if path == "/v1/storage_bindings" and method == "POST":
            return self.reply(200, {"id": "stb_1", "type": "storage_binding", "name": "team", "prefix": "team/", "purpose": "read"})
        if path == "/v1/storage_bindings/stb_1/objects":
            if "page=p2" in query:
                return self.reply(200, {"prefix": "", "data": [{"type": "file", "path": "b.csv", "size_bytes": 2}], "next_page": None})
            return self.reply(200, {"prefix": "", "data": [{"type": "dir", "path": "sub/"}], "next_page": "p2"})
        if path == "/v1/files/import":
            if b"bad" in raw:
                return self.reply(400, {"type": "error", "error": {"type": "invalid_request_error", "code": "STORAGE_UNAUTHORIZED", "message": "refused"}})
            return self.reply(200, {"id": "file_1", "type": "file", "filename": "b.png", "mime_type": "image/png"})
        if path == "/v1/storage_bindings" and method == "GET":
            return self.reply(200, {"data": [{"id": "stb_1"}], "next_page": None})
        return self.reply(200, {"id": "x"})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_DELETE(self):
        self.handle_any("DELETE")


class StorageTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k", base_url="http://127.0.0.1:%d" % cls.server.server_port, timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        LOG.clear()

    def test_bindings_browse_and_import(self):
        b = self.client.storage_bindings.create(name="team", endpoint="https://cn-bj.ufileos.com", bucket="bk", prefix="team/", access_key="ak", secret_key="sk", idempotency_key="k1")
        self.assertEqual(b.id, "stb_1")
        m, path, _, idem, raw = LOG[0]
        self.assertEqual((m, path, idem), ("POST", "/v1/storage_bindings", "k1"))
        self.assertEqual(json.loads(raw), {"name": "team", "endpoint": "https://cn-bj.ufileos.com", "bucket": "bk", "prefix": "team/", "purpose": "read", "access_key": "ak", "secret_key": "sk"})
        self.assertEqual([x.id for x in self.client.storage_bindings.list().data], ["stb_1"])
        self.client.storage_bindings.retrieve("stb_1")
        self.assertEqual([x.path for x in self.client.storage_bindings.objects("stb_1")], ["sub/", "b.csv"])
        self.assertIn("page=p2", LOG[-1][2])
        self.client.storage_bindings.objects("stb_1", prefix="sub/")
        self.assertIn("prefix=sub%2F", LOG[-1][2])
        f = self.client.files.import_(storage_binding_id="stb_1", path="sub/b.png", idempotency_key="k2")
        self.assertEqual((f.id, f.mime_type), ("file_1", "image/png"))
        self.assertEqual((LOG[-1][1], LOG[-1][3], json.loads(LOG[-1][4])), ("/v1/files/import", "k2", {"storage_binding_id": "stb_1", "path": "sub/b.png"}))
        self.client.storage_bindings.delete("stb_1")
        self.assertEqual(LOG[-1][:2], ("DELETE", "/v1/storage_bindings/stb_1"))
        with self.assertRaises(APIStatusError) as e:
            self.client.files.import_(storage_binding_id="stb_1", path="bad", idempotency_key="k3")
        self.assertEqual(e.exception.code, "STORAGE_UNAUTHORIZED")

    def test_environment_artifact_export_and_retry(self):
        self.client.environments.create(name="e", base_environment_id="env_base", artifact_export={"storage_binding_id": "stb_1", "prefix": "out/"}, extra_headers={"Idempotency-Key": "k4"})
        self.assertEqual(json.loads(LOG[-1][4]), {"name": "e", "base_environment_id": "env_base", "artifact_export": {"storage_binding_id": "stb_1", "prefix": "out/"}})
        # #469: the Sandbox spec goes in `config`; omitted, nothing is sent and the base's spec applies.
        self.client.environments.create(name="s", base_environment_id="env_base", config={"spec": "1c2g"})
        self.assertEqual(json.loads(LOG[-1][4]), {"name": "s", "base_environment_id": "env_base", "config": {"spec": "1c2g"}})
        self.client.files.retry_export("file_1")
        self.assertEqual(LOG[-1][:2], ("POST", "/v1/files/file_1/export"))

    def test_agent_workspace_agents_md(self):
        self.client.agents.create(name="a", model={"id": "m"}, workspace_agents_md=False)
        self.assertEqual(json.loads(LOG[-1][4])["workspace_agents_md"], False)
        self.client.agents.create(name="a", model={"id": "m"})
        self.assertNotIn("workspace_agents_md", json.loads(LOG[-1][4]))
        self.client.agents.update("agent_1", version=1, workspace_agents_md=True)
        self.assertEqual(json.loads(LOG[-1][4]), {"workspace_agents_md": True, "version": 1})


if __name__ == "__main__":
    unittest.main()
