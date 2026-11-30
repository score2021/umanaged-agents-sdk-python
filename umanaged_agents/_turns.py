"""Follow one input to the result reported by the MVPP Turn API.

The existing SSE subscription and history recovery keep TurnResult.events populated.
A wait timeout ends the client-side wait without interrupting the Session.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ._core import BufferOverflow, CursorLoop, EventStream, Transport, TransportError


class TurnResult:
    """status: completed | failed | cancelled | requires_action | terminated | timeout.
    `events` are this input's events (merged); `pending_functions` / `pending_confirmations` are the open
    agent.custom_tool_use / agent.tool_use(evaluated_permission=ask) events; `error` is the session.error payload."""

    def __init__(self, status: str, input_event_id: str, events: List[Dict[str, Any]], pending_functions: List[Dict[str, Any]], pending_confirmations: List[Dict[str, Any]], error: Optional[Dict[str, Any]], *, answer: Optional[str] = None):
        self.status = status
        self.input_event_id = input_event_id
        self.events = events
        self.pending_functions = pending_functions
        self.pending_confirmations = pending_confirmations
        self.error = error
        self.answer = answer

    def __repr__(self) -> str:
        return f"TurnResult(status={self.status!r}, input_event_id={self.input_event_id!r}, pending={len(self.pending_functions) + len(self.pending_confirmations)})"


class Turn:
    """Created by `client.sessions.turns.start(...)`; use as a context manager (closes the stream)."""

    def __init__(self, transport: Transport, session_id: str, *, read_timeout: float = 30.0, buffer: int = 10000, max_reconnects: int = 20):
        self._t = transport
        self.session_id = session_id
        self._read_timeout = read_timeout
        self._buffer = buffer
        self._max_reconnects = max_reconnects
        self._stream: Optional[EventStream] = None
        self._events: Dict[str, Dict[str, Any]] = {}
        self.input_event_id: Optional[str] = None
        self.reconnects = 0

    # ---------------------------------------------------------------- connection and merge
    def _open(self) -> None:
        self._close_stream()
        s = EventStream(self._t, self.session_id, read_timeout=self._read_timeout, buffer=self._buffer)
        s.__enter__()
        self._stream = s

    def _close_stream(self) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None

    def _merge(self, e: Dict[str, Any]) -> None:
        eid = e.get("id")
        if not eid:
            return
        cur = self._events.get(eid)
        if cur is None:
            self._events[eid] = e
        elif e.get("processed_at") and not cur.get("processed_at"):
            self._events[eid] = e

    def _history(self) -> None:
        page: Optional[str] = None
        seen = set()
        while True:
            q: Dict[str, Any] = {"order": "asc", "limit": 100}
            if page:
                q["page"] = page
            body = self._t.request("GET", "/sessions/" + _q(self.session_id) + "/events", query=q)
            for e in body.get("data", []):
                self._merge(e)
            page = body.get("next_page")
            if not page:
                break
            if page in seen:
                raise CursorLoop("next_page repeated")
            seen.add(page)

    def _recover(self) -> None:
        """Stream ended or failed: new stream first (buffering), then the persisted history, merged by id."""
        self.reconnects += 1
        if self.reconnects > self._max_reconnects:
            raise TransportError("follow " + self.session_id, RuntimeError("too many reconnects"))
        time.sleep(min(5.0, 0.2 * 2 ** min(self.reconnects, 5)))
        self._open()
        self._history()

    def __enter__(self) -> "Turn":
        self._open()  # before sending anything (03 §5)
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._close_stream()

    # ---------------------------------------------------------------- send and respond
    def send(self, text: str, *, idempotency_key: Optional[str] = None) -> str:
        """Send the user.message and remember its input_event_id. With a key the SDK retries transport errors with the
        same key and body; without one (#319) a transport error is raised and the message may or may not be accepted."""
        if self._stream is None:
            self._open()
        body = {"events": [{"type": "user.message", "content": [{"type": "text", "text": text}]}]}
        res = self._t.request("POST", "/sessions/" + _q(self.session_id) + "/events", json_body=body, extra_headers=_key(idempotency_key))
        ev = res["data"][0]
        self._merge(ev)
        self.input_event_id = ev["id"]
        return ev["id"]

    def _post(self, event: Dict[str, Any], idempotency_key: Optional[str]) -> Dict[str, Any]:
        res = self._t.request("POST", "/sessions/" + _q(self.session_id) + "/events", json_body={"events": [event]}, extra_headers=_key(idempotency_key))
        ev = res["data"][0]
        self._merge(ev)
        return ev

    def submit_function_result(self, call: Any, text: str, *, idempotency_key: Optional[str] = None, is_error: bool = False) -> Dict[str, Any]:
        """Answer one agent.custom_tool_use (`call` is the event from `pending_functions` or its id) with the result YOUR
        system produced. Persist the result and the key before calling: a retry must resend the same body and key, never
        execute the Function again. 409 TOOL_RESULT_CONFLICT / TOOL_CALL_CLOSED are raised, not retried."""
        event: Dict[str, Any] = {"type": "user.custom_tool_result", "custom_tool_use_id": _id(call), "content": [{"type": "text", "text": text}]}
        if is_error:
            event["is_error"] = True
        return self._post(event, idempotency_key)

    def confirm(self, call: Any, result: str, *, idempotency_key: Optional[str] = None, deny_message: Optional[str] = None) -> Dict[str, Any]:
        """Answer one agent.tool_use with evaluated_permission=ask (`call` from `pending_confirmations` or its id):
        result "allow" (the platform runs it exactly once) or "deny" (never runs; deny_message goes to the Agent).
        This is the Session owner's decision; the SDK never approves on its own."""
        if result not in ("allow", "deny"):
            raise ValueError('result must be "allow" or "deny"')
        if deny_message is not None and result != "deny":
            raise ValueError("deny_message is only valid with result=deny")
        event: Dict[str, Any] = {"type": "user.tool_confirmation", "tool_use_id": _id(call), "result": result}
        if deny_message is not None:
            event["deny_message"] = deny_message
        return self._post(event, idempotency_key)

    def interrupt(self, *, idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Request an interrupt of THIS input (user.interrupt with target_input_event_id). Accepting it is not the stop:
        wait() then returns cancelled (or the input's real end if it finished first). The Session stays open."""
        if self.input_event_id is None:
            raise ValueError("send() or attach() first")
        return self._post({"type": "user.interrupt", "target_input_event_id": self.input_event_id}, idempotency_key)

    def files(self, *, wait: float = 10.0) -> List[Dict[str, Any]]:
        """Session files produced by THIS input: those collected from the outputs directory after the input ended and
        those it delivered with deliver_file, from GET /files with scope_id. Collection runs just after the input ends,
        so this polls for up to `wait` seconds until the input has files and all are downloadable (an input that wrote
        none returns [] after `wait`; wait=0 reads once). Same file names in other inputs are other versions."""
        if self.input_event_id is None:
            raise ValueError("send() or attach() first")
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            out = self._input_files()
            left = deadline - time.monotonic()
            if (out and all(f.get("downloadable") for f in out)) or left <= 0:
                return out
            time.sleep(min(0.5, left))

    def _input_files(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        after: Optional[str] = None
        seen = set()
        while True:
            q: Dict[str, Any] = {"scope_id": self.session_id, "limit": 100}
            if after:
                q["after_id"] = after
            body = self._t.request("GET", "/files", query=q)
            out.extend(f for f in body.get("data", []) if f.get("input_event_id") == self.input_event_id)
            if not body.get("has_more"):
                return out
            after = body.get("last_id")
            if not after or after in seen:
                raise CursorLoop("after_id missing or repeated")
            seen.add(after)

    def attach(self, input_event_id: str) -> None:
        """Follow an input sent earlier (e.g. after a client restart): history is read on the first wait()."""
        self.input_event_id = input_event_id
        self._history()

    def _collect_events(self, timeout: float = 0.0) -> None:
        stream = self._stream
        if stream is None:
            return
        for _ in range(self._buffer):
            try:
                event = stream.get(timeout=timeout)
            except (StopIteration, BufferOverflow, TransportError):
                self._recover()
                return
            if event is None:
                return
            self._merge(event.model_dump(mode="json"))
            timeout = 0.0

    def _input_events(self, input_id: str) -> List[Dict[str, Any]]:
        return [event for event in self._events.values()
                if event.get("input_event_id") == input_id or event.get("id") == input_id]

    def _result(self, input_id: str, snapshot: Dict[str, Any]) -> TurnResult:
        # The server owns the set of open actions. Historical events only supply extra event fields.
        functions: List[Dict[str, Any]] = []
        confirmations: List[Dict[str, Any]] = []
        for action in snapshot["pending_actions"]:
            function = action["type"] == "function"
            event = {
                **self._events.get(action["id"], {}),
                "id": action["id"],
                "input_event_id": input_id,
                "type": "agent.custom_tool_use" if function else "agent.tool_use",
                "name": action["name"],
                "input": action["input"],
            }
            if function:
                functions.append(event)
            else:
                event["evaluated_permission"] = "ask"
                confirmations.append(event)
        return TurnResult(snapshot["status"], input_id, self._input_events(input_id),
                          functions, confirmations, snapshot["error"], answer=snapshot["answer"])

    def wait(self, timeout: float) -> TurnResult:
        """Wait for the server's result for this input. A local timeout leaves the Session running."""
        input_id = self.input_event_id
        if input_id is None:
            raise ValueError("send() or attach() first")
        deadline = time.monotonic() + timeout
        path = "/sessions/" + _q(self.session_id) + "/turns/" + _q(input_id)
        if self._stream is None and timeout > 0:
            self._open()
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # Leave time for the response after the server's wait, and drain the event buffer between polls.
            wait_ms = int(min(1.0, remaining / 2, self._t.timeout / 2) * 1000)
            try:
                snapshot = self._t.request("GET", path, query={"wait_ms": wait_ms}, deadline=deadline)
            except TimeoutError:
                break
            if snapshot["status"] != "running":
                # Recover an interrupted stream as before, and read the persisted event fields for this result.
                self._collect_events()
                self._history()
                return self._result(input_id, snapshot)
            remaining = deadline - time.monotonic()
            if remaining > 0:
                self._collect_events(timeout=min(0.1, remaining))
        return TurnResult("timeout", input_id, self._input_events(input_id), [], [], None)


def _id(call: Any) -> str:
    """An event (dict / Obj from this SDK) or its id."""
    if isinstance(call, str):
        return call
    if hasattr(call, "model_dump"):
        call = call.model_dump(mode="json")
    if isinstance(call, dict) and isinstance(call.get("id"), str):
        return call["id"]
    raise TypeError("expected the tool-use event or its id")


def _key(idempotency_key: Optional[str]) -> Dict[str, str]:
    """The Idempotency-Key header, or none (#319: optional; a keyless write is never retried by the SDK)."""
    return {"Idempotency-Key": idempotency_key} if idempotency_key else {}


def _q(v: str) -> str:
    import urllib.parse

    return urllib.parse.quote(v, safe="")
