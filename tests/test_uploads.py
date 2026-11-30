"""Offline tests of chunked uploads (#518): upload_file creates the upload, sends every part with its sha256 (a part
that fails once with 503 is sent again), and returns the File from complete. Local fake server only."""
import hashlib
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from umanaged_agents import Client

PART = 4
STATE = {"parts": {}, "fail_once": {2}, "log": []}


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
        path = self.path.partition("?")[0]
        STATE["log"].append((method, path))
        if method == "POST" and path == "/v1/uploads":
            body = json.loads(raw)
            STATE["declared"] = body
            count = -(-body["size_bytes"] // PART)
            return self.reply(200, {"id": "upload_1", "type": "upload", "part_size": PART, "part_count": count, "state": "pending", "parts": []})
        if method == "PUT" and path.startswith("/v1/uploads/upload_1/parts/"):
            part = int(path.rsplit("/", 1)[1])
            if part in STATE["fail_once"]:
                STATE["fail_once"].discard(part)
                return self.reply(503, {"type": "error", "error": {"type": "api_error", "code": "SERVICE_UNAVAILABLE", "message": "retry"}})
            if self.headers.get("x-part-sha256") != hashlib.sha256(raw).hexdigest() or self.headers.get("content-type") != "application/octet-stream":
                return self.reply(400, {"type": "error", "error": {"type": "invalid_request_error", "code": "INVALID_ARGUMENT", "message": "bad part"}})
            STATE["parts"][part] = raw
            return self.reply(200, {"part_number": part, "size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()})
        if method == "POST" and path == "/v1/uploads/upload_1/complete":
            data = b"".join(STATE["parts"][k] for k in sorted(STATE["parts"]))
            return self.reply(200, {"id": "file_1", "type": "file", "size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        return self.reply(404, {"type": "error", "error": {"type": "invalid_request_error", "code": "RESOURCE_NOT_FOUND", "message": "x"}})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")


class UploadsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k", base_url=f"http://127.0.0.1:{cls.server.server_port}", max_retries=2)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def test_upload_file_sends_every_part_and_returns_the_file(self):
        data = b"0123456789"  # 3 parts of PART bytes: 4 + 4 + 2
        with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as f:
            f.write(data)
        try:
            file = self.client.uploads.upload_file(f.name)
        finally:
            os.unlink(f.name)
        self.assertEqual(STATE["declared"]["size_bytes"], 10)
        self.assertEqual(STATE["declared"]["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(STATE["parts"], {1: b"0123", 2: b"4567", 3: b"89"})
        self.assertEqual(STATE["log"].count(("PUT", "/v1/uploads/upload_1/parts/2")), 2)  # retried after the 503
        self.assertEqual((file.id, file.sha256), ("file_1", hashlib.sha256(data).hexdigest()))


if __name__ == "__main__":
    unittest.main()
