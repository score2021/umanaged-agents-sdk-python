"""Offline tests of the 1.0.0a4 additions: Function / approval / interrupt helpers, this input's files, environment
create, proxy 502/504 retries, server error messages and private-CA TLS. Local fake servers only."""
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from umanaged_agents import Client, APIStatusError, CursorLoop, TransportError

LOG = []
ROUTES = {}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send_json(self, status, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.send_header("request-id", "req_a")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self, method):
        n = int(self.headers.get("content-length") or 0)
        raw = self.rfile.read(n) if n else b""
        path, _, query = self.path.partition("?")
        LOG.append((method, path, query, self.headers.get("Idempotency-Key"), json.loads(raw) if raw else None))
        if path.endswith("/events/stream"):
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.send_header("connection", "close")
            self.end_headers()
            self.wfile.write(b": connected\n\n")
            self.wfile.flush()
            self.close_connection = True
            return
        plan = ROUTES.get((method, path))
        if callable(plan):
            return plan(self, json.loads(raw) if raw else None, query)
        if isinstance(plan, list) and plan:
            return self.send_json(*plan.pop(0))
        self.send_json(404, {"error": {"code": "RESOURCE_NOT_FOUND", "message": "no such object"}})

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")


def echo(self, body, query):
    e = dict(body["events"][0], id="sevt_" + str(len(LOG)), processed_at=None, input_event_id="sevt_in")
    self.send_json(200, {"data": [e]})


class AccessTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port
        cls.client = Client(api_key="k", base_url=cls.base, timeout=5)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        LOG.clear()
        ROUTES.clear()

    def test_list_filters_658(self):
        """#658: Agents q/order, Sessions environment_id and Files own_key reach the query, also on the next page."""
        def paged(self, body, query):
            self.send_json(200, {"data": [{"id": "x"}], "next_page": None if "page=" in query else "c1"})
        def files(self, body, query):
            self.send_json(200, {"data": [{"id": "f"}], "has_more": "after_id" not in query, "first_id": "f", "last_id": "f"})
        ROUTES[("GET", "/v1/agents")] = paged
        ROUTES[("GET", "/v1/sessions")] = paged
        ROUTES[("GET", "/v1/files")] = files
        list(self.client.agents.list(q="报告 1", order="asc", limit=1))
        list(self.client.sessions.list(environment_id="env_1"))
        list(self.client.files.list(own_key=True))
        got = [(c[1], c[2]) for c in LOG]
        self.assertEqual(got, [
            ("/v1/agents", "limit=1&q=%E6%8A%A5%E5%91%8A+1&order=asc"),
            ("/v1/agents", "limit=1&page=c1&q=%E6%8A%A5%E5%91%8A+1&order=asc"),
            ("/v1/sessions", "environment_id=env_1"),
            ("/v1/sessions", "page=c1&environment_id=env_1"),
            ("/v1/files", "own_key=true"),
            ("/v1/files", "after_id=f&own_key=true"),
        ])

    def test_turn_function_confirmation_interrupt_bodies(self):
        ROUTES[("POST", "/v1/sessions/s/events")] = echo
        with self.client.sessions.turns.start("s") as turn:
            turn.input_event_id = "sevt_in"
            turn.submit_function_result({"id": "sevt_fn", "type": "agent.custom_tool_use"}, "threshold=15", idempotency_key="k-fn")
            turn.submit_function_result("sevt_fn2", "boom", idempotency_key="k-fn2", is_error=True)
            turn.confirm({"id": "sevt_mcp"}, "allow", idempotency_key="k-ok")
            turn.confirm("sevt_mcp2", "deny", deny_message="不允许写入", idempotency_key="k-no")
            turn.interrupt(idempotency_key="k-int")
            with self.assertRaises(ValueError):
                turn.confirm("x", "maybe", idempotency_key="k")
            with self.assertRaises(ValueError):
                turn.confirm("x", "allow", deny_message="m", idempotency_key="k")
            turn.submit_function_result("sevt_fn3", "no key")  # #319: the key is optional; none is sent
            with self.assertRaises(TypeError):
                turn.submit_function_result({"name": "no id"}, "t", idempotency_key="k")
        posts = [(c[3], c[4]["events"]) for c in LOG if c[0] == "POST"]
        self.assertEqual(posts, [
            ("k-fn", [{"type": "user.custom_tool_result", "custom_tool_use_id": "sevt_fn", "content": [{"type": "text", "text": "threshold=15"}]}]),
            ("k-fn2", [{"type": "user.custom_tool_result", "custom_tool_use_id": "sevt_fn2", "content": [{"type": "text", "text": "boom"}], "is_error": True}]),
            ("k-ok", [{"type": "user.tool_confirmation", "tool_use_id": "sevt_mcp", "result": "allow"}]),
            ("k-no", [{"type": "user.tool_confirmation", "tool_use_id": "sevt_mcp2", "result": "deny", "deny_message": "不允许写入"}]),
            ("k-int", [{"type": "user.interrupt", "target_input_event_id": "sevt_in"}]),
            (None, [{"type": "user.custom_tool_result", "custom_tool_use_id": "sevt_fn3", "content": [{"type": "text", "text": "no key"}]}]),
        ])

    def test_optional_key_methods_send_no_key_and_are_not_retried(self):
        """#319: methods whose idempotency_key became optional send no header without one, and a keyless write is
        never repeated by the SDK (a 502 surfaces); with the key it is retried as before."""
        ROUTES[("POST", "/v1/sessions/s/events")] = [(502, {}), (200, {"data": [{"id": "sevt_a", "type": "user.archive"}]})]
        with self.assertRaises(APIStatusError) as e:
            self.client.sessions.unarchive("s")
        self.assertEqual(e.exception.status_code, 502)
        ROUTES[("POST", "/v1/sessions/s/events")] = [(502, {}), (200, {"data": [{"id": "sevt_b", "type": "user.unarchive"}]})]
        self.assertEqual(self.client.sessions.unarchive("s", idempotency_key="k-u").id, "sevt_b")
        ROUTES[("POST", "/v1/sessions/s/events")] = echo
        with self.client.sessions.turns.start("s") as turn:
            turn.send("hello")
            turn.interrupt()
        self.client.sessions.interrupt("s")
        self.client.sessions.retry_environment("s")
        self.assertEqual([c[3] for c in LOG if c[:2] == ("POST", "/v1/sessions/s/events")], [None, "k-u", "k-u", None, None, None, None])

    def test_session_interrupt_and_environment_create(self):
        ROUTES[("POST", "/v1/sessions/s/events")] = echo
        ROUTES[("POST", "/v1/environments")] = [(200, {"id": "env_mine", "name": "mine", "is_base": False})]
        self.client.sessions.interrupt("s", idempotency_key="k1")
        self.client.sessions.interrupt("s", idempotency_key="k2", target_input_event_id="sevt_x")
        env = self.client.environments.create(name="mine", base_environment_id="env_ucloud_base", init_script="echo hi", extra_headers={"Idempotency-Key": "k-env"})
        self.assertEqual(env.id, "env_mine")
        self.assertEqual([(c[3], c[4]) for c in LOG], [
            ("k1", {"events": [{"type": "user.interrupt"}]}),
            ("k2", {"events": [{"type": "user.interrupt", "target_input_event_id": "sevt_x"}]}),
            ("k-env", {"name": "mine", "base_environment_id": "env_ucloud_base", "init_script": "echo hi"}),
        ])

    def test_turn_files_filters_this_input_across_pages(self):
        pages = {
            "": {"data": [{"id": "f1", "input_event_id": "sevt_old"}, {"id": "f2", "input_event_id": "sevt_in", "downloadable": True}], "has_more": True, "first_id": "f1", "last_id": "f2"},
            "f2": {"data": [{"id": "f3", "input_event_id": None}, {"id": "f4", "input_event_id": "sevt_in", "downloadable": True}], "has_more": False, "first_id": "f3", "last_id": "f4"},
        }
        ROUTES[("GET", "/v1/files")] = lambda h, b, q: h.send_json(200, pages[dict(p.split("=") for p in q.split("&")).get("after_id", "")])
        with self.client.sessions.turns.start("s") as turn:
            turn.input_event_id = "sevt_in"
            self.assertEqual([f["id"] for f in turn.files()], ["f2", "f4"])
        self.assertIn("scope_id=s", [c for c in LOG if c[1] == "/v1/files"][0][2])
        ROUTES[("GET", "/v1/files")] = lambda h, b, q: h.send_json(200, {"data": [], "has_more": True, "last_id": "same"})
        with self.client.sessions.turns.start("s") as turn:
            turn.input_event_id = "sevt_in"
            with self.assertRaises(CursorLoop):
                turn.files()

    def test_turn_files_waits_for_collection_after_the_input(self):
        # #531: the outputs directory is collected just after the input ends; files() polls until this input's files
        # are listed and downloadable, bounded by `wait`.
        replies = [
            {"data": [], "has_more": False},
            {"data": [{"id": "f1", "input_event_id": "sevt_in", "downloadable": False}], "has_more": False},
            {"data": [{"id": "f1", "input_event_id": "sevt_in", "downloadable": True}], "has_more": False},
        ]
        ROUTES[("GET", "/v1/files")] = lambda h, b, q: h.send_json(200, replies.pop(0) if len(replies) > 1 else replies[0])
        with self.client.sessions.turns.start("s") as turn:
            turn.input_event_id = "sevt_in"
            self.assertEqual([(f["id"], f["downloadable"]) for f in turn.files(wait=5)], [("f1", True)])
        ROUTES[("GET", "/v1/files")] = lambda h, b, q: h.send_json(200, {"data": [], "has_more": False})
        with self.client.sessions.turns.start("s") as turn:
            turn.input_event_id = "sevt_in"
            started = time.monotonic()
            self.assertEqual(turn.files(wait=0), [])
            self.assertLess(time.monotonic() - started, 0.5)
            started = time.monotonic()
            self.assertEqual(turn.files(wait=1), [])
            self.assertGreaterEqual(time.monotonic() - started, 0.9)

    def test_proxy_502_504_retry_reads_and_keyed_writes_only(self):
        ROUTES[("GET", "/v1/models")] = [(502, {"raw": "bad gateway"}), (504, {}), (200, {"data": [{"id": "m"}]})]
        self.assertEqual(self.client.models.list().data[0].id, "m")
        ROUTES[("POST", "/v1/agents")] = [(502, {}), (200, {"id": "a", "version": 1})]
        with self.assertRaises(APIStatusError) as e:
            self.client.agents.create(name="x", model={"id": "m"})  # no key: never repeated
        self.assertEqual(e.exception.status_code, 502)
        self.assertEqual(self.client.agents.create(name="x", model={"id": "m"}, extra_headers={"Idempotency-Key": "same"}).id, "a")
        self.assertEqual(sum(1 for c in LOG if c[:2] == ("GET", "/v1/models")), 3)
        self.assertEqual([c[3] for c in LOG if c[:2] == ("POST", "/v1/agents")], [None, "same"])

    def test_error_carries_server_message_not_the_key(self):
        ROUTES[("GET", "/v1/sessions/s")] = [(409, {"error": {"code": "SESSION_BUSY", "message": "Session has an active input."}})]
        with self.assertRaises(APIStatusError) as e:
            self.client.sessions.retrieve("s")
        self.assertEqual((e.exception.code, e.exception.message), ("SESSION_BUSY", "Session has an active input."))
        self.assertIn("Session has an active input.", str(e.exception))
        self.assertNotIn("'k'", str(e.exception))
        ROUTES[("GET", "/v1/sessions/t")] = [(500, {"error": "not an object"})] * 3
        with self.assertRaises(APIStatusError) as e2:
            self.client.sessions.retrieve("t")
        self.assertIsNone(e2.exception.code)

    def test_tls_options_never_disable_verification(self):
        loose = ssl.create_default_context()
        loose.check_hostname = False
        loose.verify_mode = ssl.CERT_NONE
        with self.assertRaises(ValueError):
            Client(api_key="k", base_url="https://h", ssl_context=loose)
        with self.assertRaises(ValueError):
            Client(api_key="k", base_url="https://h", ca_file="x.pem", ssl_context=ssl.create_default_context())


@unittest.skipUnless(shutil.which("openssl"), "openssl CLI needed to mint a test CA")
class PrivateCaTest(unittest.TestCase):
    def test_ca_file_and_env_trust_a_private_ca_and_default_rejects_it(self):
        d = tempfile.mkdtemp()
        try:
            run = lambda *a: subprocess.run(["openssl", *a], cwd=d, check=True, capture_output=True)  # noqa: E731
            run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=mvpp-test-ca", "-keyout", "ca.key", "-out", "ca.crt",
                "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign",
                "-addext", "subjectKeyIdentifier=hash")
            run("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=127.0.0.1", "-keyout", "srv.key", "-out", "srv.csr")
            with open(os.path.join(d, "ext.cnf"), "w") as f:
                f.write("subjectAltName=IP:127.0.0.1\nauthorityKeyIdentifier=keyid:always\n")
            run("x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-days", "2", "-out", "srv.crt", "-extfile", "ext.cnf")
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(os.path.join(d, "srv.crt"), os.path.join(d, "srv.key"))
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            base = "https://127.0.0.1:%d" % server.server_port
            ROUTES[("GET", "/v1/models")] = lambda h, b, q: h.send_json(200, {"data": [{"id": "m"}]})
            try:
                ca = os.path.join(d, "ca.crt")
                options = dict(api_key="k", base_url=base, timeout=5, max_retries=0)
                with patch.dict(os.environ, {}, clear=True):
                    with self.assertRaises(TransportError):
                        Client(**options).models.list()
                    with patch("certifi.where", return_value=ca):
                        self.assertEqual(Client(**options).models.list().data[0].id, "m")
                        with self.assertRaises(TransportError):
                            Client(**{**options, "base_url": base.replace("127.0.0.1", "localhost")}).models.list()
                    for env in ("MVPP_CA_FILE", "SSL_CERT_FILE"):
                        with patch.dict(os.environ, {env: ca}), patch("certifi.where", side_effect=AssertionError):
                            self.assertEqual(Client(**options).models.list().data[0].id, "m")
                    with patch("certifi.where", side_effect=AssertionError):
                        self.assertEqual(Client(**options, ca_file=ca).models.list().data[0].id, "m")
                        context = ssl.create_default_context(cafile=ca)
                        self.assertEqual(Client(**options, ssl_context=context).models.list().data[0].id, "m")
            finally:
                server.shutdown()
                server.server_close()
        finally:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
