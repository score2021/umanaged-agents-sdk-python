"""Offline tests of the 1.0.0a5 Skill writes (#86): multipart create / new version, update, rollback, delete, GitHub
scan / import, ZIP download, preset listing and the SKILL_LIMIT_EXCEEDED envelope. Local fake server only."""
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

    def reply(self, status, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        path, _, query = self.path.partition("?")
        LOG.append((method, path, query, self.headers.get("content-type", ""), raw))
        if path == "/v1/skills" and method == "POST":
            if b"too-big" in raw:
                return self.reply(413, {"type": "error", "error": {"type": "request_too_large", "code": "SKILL_LIMIT_EXCEEDED", "message": "文件数 501 超过上限 500。", "limit": {"name": "files", "max": 500, "actual": 501}}})
            return self.reply(200, {"id": "skill_a", "type": "skill", "latest_version": "v_1", "seq": 1})
        if path.endswith("/content"):
            return self.reply(200, b"PK\x05\x06" + b"\0" * 18, "application/zip")
        if path == "/v1/skills/skill_a/agents" and method == "GET":
            return self.reply(200, {"data": [{"agent_id": "agent_1", "agent_name": "a", "agent_version": 3, "pinned_version": "v_1",
                                              "latest_version": "v_2", "outdated": True, "bound_as_latest": True}], "next_page": None})
        if path == "/v1/skills" and method == "GET":
            return self.reply(200, {"data": [{"id": "skill_preset_pdf", "source_type": "preset"}], "next_page": None})
        return self.reply(200, {"ok": True})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_DELETE(self):
        self.handle_any("DELETE")


class SkillsTest(unittest.TestCase):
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

    def test_create_version_update_rollback_delete(self):
        s = self.client.skills.create(file=("pdf.zip", b"PKzip"), display_title="PDF", protection_enabled=True)
        self.assertEqual(s.id, "skill_a")
        m, path, _, ctype, raw = LOG[0]
        self.assertEqual((m, path), ("POST", "/v1/skills"))
        self.assertTrue(ctype.startswith("multipart/form-data; boundary="))
        self.assertIn(b'name="display_title"\r\n\r\nPDF', raw)
        self.assertIn(b'name="protection_enabled"\r\n\r\ntrue', raw)
        self.assertIn(b'filename="pdf.zip"', raw)
        self.client.skills.versions.create("skill_a", file=("SKILL.md", b"---\nname: a\n---\n"))
        self.client.skills.update("skill_a", display_title="New")
        self.client.skills.rollback("skill_a", version="v_1")
        self.client.skills.delete("skill_a")
        self.assertEqual([(c[0], c[1]) for c in LOG[1:]], [
            ("POST", "/v1/skills/skill_a/versions"),
            ("POST", "/v1/skills/skill_a"),
            ("POST", "/v1/skills/skill_a/rollback"),
            ("DELETE", "/v1/skills/skill_a"),
        ])
        self.assertEqual(json.loads(LOG[2][4]), {"display_title": "New"})
        self.assertEqual(json.loads(LOG[3][4]), {"version": "v_1"})

    def test_github_download_presets_and_limit_error(self):
        self.client.skills.github.scan(input="anthropics/skills")
        self.client.skills.github.import_(repo={"owner": "o", "repo": "r", "commit_sha": "a" * 40}, selected=[{"path": "skills/pdf"}])
        self.assertEqual(json.loads(LOG[0][4]), {"input": "anthropics/skills"})
        self.assertEqual(json.loads(LOG[1][4]), {"repo": {"owner": "o", "repo": "r", "commit_sha": "a" * 40}, "selected": [{"path": "skills/pdf"}]})
        z = self.client.skills.versions.download("skill_a", "v_1")
        self.assertTrue(z.content.startswith(b"PK"))
        page = self.client.skills.list(source="preset")
        self.assertEqual([x.source_type for x in page], ["preset"])
        self.assertIn("source=preset", LOG[-1][2])
        with self.assertRaises(APIStatusError) as e:
            self.client.skills.create(file=("too-big.zip", b"too-big"))
        self.assertEqual(e.exception.status_code, 413)
        self.assertEqual(e.exception.code, "SKILL_LIMIT_EXCEEDED")
        self.assertIn("501", e.exception.message)

    def test_list_agents_reads_the_skill_agents_route(self):
        LOG.clear()
        rows = list(self.client.skills.list_agents("skill_a"))
        self.assertEqual([(r.agent_id, r.pinned_version, r.outdated) for r in rows], [("agent_1", "v_1", True)])
        self.assertEqual(LOG[-1][:2], ("GET", "/v1/skills/skill_a/agents"))


if __name__ == "__main__":
    unittest.main()
