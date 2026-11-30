"""Offline tests of the stream / turn-following / close contract (P1-1, P1-2, P1-4) against a scripted HTTP server."""
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from umanaged_agents import Client, BufferOverflow, CursorLoop

STATE = {}


def ev(i, typ, iid=None, **kw):
    return dict({"id": i, "type": typ, "processed_at": "t", "input_event_id": iid}, **kw)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path.endswith("/events/stream"):
            STATE["streams"] = STATE.get("streams", 0) + 1
            self.send_response(200)
            self.send_header("content-type", "text/event-stream")
            self.end_headers()
            plan = STATE.get("stream_plan", [])
            mode = plan.pop(0) if plan else "heartbeat"
            if mode == "eof":
                self.wfile.write(b": connected\n\n")
                self.wfile.flush()
                self.close_connection = True
                return
            if mode == "flood":
                for i in range(50):
                    self.wfile.write(("data: " + json.dumps(ev("f%d" % i, "agent.message", "old")) + "\n\n").encode())
                self.wfile.flush()
                time.sleep(1.5)
                self.close_connection = True
                return
            if mode == "live":
                for e in STATE.get("live", []):
                    self.wfile.write(("data: " + json.dumps(e) + "\n\n").encode())
                self.wfile.flush()
            # heartbeat-only until the client goes away
            try:
                for _ in range(40):
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass
            return
        if path == "/v1/sessions/s1/turns/in2":
            wait_ms = int(parse_qs(urlsplit(self.path).query)["wait_ms"][0])
            STATE.setdefault("turn_waits", []).append(wait_ms)
            replies = STATE.setdefault("turn_replies", [{"status": "running"}])
            reply = replies.pop(0) if len(replies) > 1 else replies[0]
            return self._json(200, {"input_event_id": "in2", "answer": None, "error": None, "pending_actions": [], **reply})
        if path.endswith("/events"):
            STATE["history_reads"] = STATE.get("history_reads", 0) + 1
            return self._json(200, {"data": STATE.get("history", []), "next_page": None})
        if path == "/v1/sessions/s1":
            st = STATE.get("statuses", ["closed"])
            return self._json(200, {"id": "s1", "status": st.pop(0) if len(st) > 1 else st[0]})
        if path == "/v1/loop":
            return self._json(200, {"data": [{"id": "x"}], "next_page": "same"})
        self._json(404, {"error": {"code": "RESOURCE_NOT_FOUND"}})

    def do_POST(self):
        n = int(self.headers.get("content-length") or 0)
        body = json.loads(self.rfile.read(n) or b"{}")
        STATE.setdefault("posts", []).append((self.path, self.headers.get("idempotency-key"), body))
        e = body["events"][0]
        if e["type"] == "user.message":
            return self._json(200, {"data": [ev("in2", "user.message", "in2", processed_at=None)]})
        return self._json(200, {"data": [ev("c1", e["type"])]})


class FollowTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.client = Client(api_key="k", base_url="http://127.0.0.1:%d" % cls.server.server_port, timeout=5, max_retries=0)

    def setUp(self):
        STATE.clear()

    def test_heartbeat_only_times_out_without_cancelling(self):
        with self.client.sessions.turns.start("s1") as turn:
            turn.send("hi", idempotency_key="k1")
            t0 = time.monotonic()
            r = turn.wait(timeout=1.0)
        self.assertEqual(r.status, "timeout")
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual([p[2]["events"][0]["type"] for p in STATE["posts"]], ["user.message"])  # no interrupt/close sent

    def test_eof_recovers_from_history_and_old_turn_never_ends_new_one(self):
        STATE["stream_plan"] = ["eof", "heartbeat"]
        STATE["history"] = [
            ev("old", "user.message", "old"),
            ev("oldidle", "session.status_idle", "old", stop_reason={"type": "end_turn"}),
            ev("in2", "user.message", "in2"),
            ev("m", "agent.message", "in2", content=[{"type": "text", "text": "done"}]),
            ev("idle2", "session.status_idle", "in2", stop_reason={"type": "end_turn"}),
        ]
        STATE["turn_replies"] = [{"status": "completed", "answer": "server reply"}]
        with self.client.sessions.turns.start("s1") as turn:
            turn.send("hi", idempotency_key="k2")
            r = turn.wait(timeout=10)
        self.assertEqual(r.status, "completed")
        self.assertEqual(r.answer, "server reply")
        self.assertGreaterEqual(turn.reconnects, 1)
        self.assertGreaterEqual(STATE["history_reads"], 1)
        # The updated copy of the input (processed_at now set) replaced the accepted one.
        self.assertTrue(next(e for e in r.events if e["id"] == "in2")["processed_at"])

    def test_requires_action_returns_pending_without_executing(self):
        STATE["stream_plan"] = ["live"]
        STATE["live"] = [
            ev("fn1", "agent.custom_tool_use", "in2", name="get_rules", input={}),
            ev("ask1", "agent.tool_use", "in2", name="write", mcp_server_name="crm", input={}, evaluated_permission="ask"),
            ev("ra", "session.status_idle", "in2", stop_reason={"type": "requires_action", "event_ids": ["fn1", "ask1"]}),
        ]
        STATE["turn_replies"] = [{"status": "requires_action", "pending_actions": [
            {"id": "fn1", "type": "function", "name": "get_rules", "input": {}},
            {"id": "ask2", "type": "approval", "name": "write", "input": {}},
        ]}]
        with self.client.sessions.turns.start("s1") as turn:
            turn.send("hi", idempotency_key="k3")
            r = turn.wait(timeout=5)
        self.assertEqual(r.status, "requires_action")
        self.assertEqual([e["id"] for e in r.pending_functions], ["fn1"])
        self.assertEqual([e["id"] for e in r.pending_confirmations], ["ask2"])
        self.assertEqual(r.pending_confirmations[0]["type"], "agent.tool_use")
        self.assertEqual(len(STATE["posts"]), 1)  # nothing executed or confirmed by the helper

    def test_buffer_overflow_is_loud_and_recovered(self):
        STATE["stream_plan"] = ["flood"]
        from umanaged_agents._core import EventStream

        with EventStream(self.client._transport, "s1", read_timeout=10, buffer=10) as s:  # tiny buffer from the start
            time.sleep(0.8)  # consumer not reading while 50 events arrive
            with self.assertRaises(BufferOverflow):
                list(s)

    def test_close_releases_thread_and_buffer(self):
        STATE["stream_plan"] = ["heartbeat"]
        s = self.client.sessions.events.stream("s1").__enter__()
        thread = s._thread
        s.close()
        self.assertFalse(thread.is_alive())
        self.assertEqual(s._queue.qsize(), 0)

    def test_cursor_loop_stops(self):
        from umanaged_agents._core import Page

        page = Page({"data": [{"id": "x"}], "next_page": "same"}, lambda p: Page({"data": [{"id": "y"}], "next_page": "same"}, lambda q: None))
        with self.assertRaises(CursorLoop):
            list(page)

    def test_close_waits_for_confirmed_release(self):
        STATE["statuses"] = ["closing", "closing", "closed"]
        STATE["history"] = []
        r = self.client.sessions.close("s1", idempotency_key="close-1", timeout=10)
        self.assertEqual(r.status, "closed")
        STATE["statuses"] = ["closing"]
        STATE["history"] = [ev("err", "session.error", None, error={"code": "RESOURCE_STOP_UNCONFIRMED"})]
        r = self.client.sessions.close("s1", idempotency_key="close-2", timeout=1)
        self.assertEqual(r.status, "timeout")
        self.assertEqual(r.errors[0]["code"], "RESOURCE_STOP_UNCONFIRMED")


if __name__ == "__main__":
    unittest.main()
