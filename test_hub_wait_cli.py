"""tools/hub_wait.py: loops the wait_url while waiting, exits 0 / 2 / 3.

The second half covers the sequential respond-and-wait fast path: answer, verify every receipt, and
only then wait on the confirmed wait_url.
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent / "tools"))
import hub_wait  # noqa: E402

from agent_guidance import HUB_WAIT_CLI, SERVER_INSTRUCTIONS  # noqa: E402

URL = "http://127.0.0.1:4444/api/wait/wh_abc"
HUB = "http://127.0.0.1:4444"


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ScriptedOpener:
    """Answers each GET with the next scripted item: a dict, or an exception to raise."""

    def __init__(self, clock, script, seconds_per_poll=100.0):
        self.clock, self.script, self.step, self.urls = clock, list(script), seconds_per_poll, []

    def open(self, url, timeout):
        self.urls.append((url, timeout))
        self.clock.now += self.step
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, BaseException):
            item = item()  # a factory: a repeated HTTPError must be a fresh one, its body is read once
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, bytes):
            return io.BytesIO(item)
        return io.BytesIO(json.dumps(item).encode("utf-8"))


def make_receipt(accepted=True, handle=None, url=None, **extra):
    """A respond receipt shaped like `POST /api/sessions/<id>/respond` answers."""
    receipt = {"accepted": accepted, "session_id": "s1", "turn_id": "turn-1",
               "status": "running", "wait_handle": handle,
               "wait_url": url if url is not None else (f"{HUB}/api/wait/{handle}" if handle else None),
               "response": {"resolved_request_id": "r1", "approval_action": "approve"}}
    receipt.update(extra)
    return receipt


def http_error(code, body="{}"):
    return urllib.error.HTTPError(URL, code, "error", {}, io.BytesIO(body.encode("utf-8")))


SCRIPT = Path(__file__).parent / "tools" / "hub_wait.py"


class MockHubServer:
    """Small real HTTP hub for the smart waiter CLI tests (wait handles, sessions, respond)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.wait_calls = {}
        self.wait_behaviors = {}
        self.session_calls = 0
        self.session_provider = None
        self.post_calls = []
        self.respond_receipt = None
        self.server = None
        self.base_url = ""

    def start(self):
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _json(self, code, payload):
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                try:
                    self.wfile.write(raw)
                except OSError:
                    pass

            def do_GET(self):
                path = self.path.split("?", 1)[0]
                if path == "/api/sessions":
                    with hub.lock:
                        hub.session_calls += 1
                        provider = hub.session_provider
                        call_no = hub.session_calls
                    payload = provider(call_no) if provider else {"sessions": []}
                    self._json(200, payload)
                    return
                if path.startswith("/api/wait/"):
                    handle = path.rsplit("/", 1)[-1]
                    with hub.lock:
                        count = hub.wait_calls.get(handle, 0) + 1
                        hub.wait_calls[handle] = count
                        behavior = hub.wait_behaviors.get(handle)
                    if callable(behavior):
                        status, payload, delay = behavior(count)
                    else:
                        status, payload, delay = 200, {"state": "waiting"}, 0.05
                    if delay:
                        time.sleep(delay)
                    self._json(status, payload)
                    return
                self._json(404, {"detail": "not found"})

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8")) if length else None
                with hub.lock:
                    hub.post_calls.append({
                        "path": self.path,
                        "body": body,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    })
                    receipt = hub.respond_receipt
                if callable(receipt):
                    receipt = receipt()
                if receipt is None:
                    receipt = {
                        "accepted": True, "session_id": "s1", "turn_id": "turn-1",
                        "wait_handle": "wh_respond",
                        "wait_url": f"{hub.base_url}/api/wait/wh_respond",
                    }
                if isinstance(receipt, tuple):
                    status, payload = receipt
                else:
                    status, payload = 200, receipt
                self._json(status, payload)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return self

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()


class ScriptedTransport:
    """Records every POST/GET and answers each one with the next scripted item.

    An item is a dict (JSON body), bytes (a raw body) or an exception to raise; a callable item is
    called for a fresh instance (a repeated HTTPError's body can be read only once).
    """

    def __init__(self, clock, script, seconds_per_call=0.0):
        self.clock, self.script = clock, list(script)
        self.seconds_per_call, self.calls = seconds_per_call, []

    @property
    def posts(self):
        return [call for call in self.calls if call["method"] == "POST"]

    @property
    def gets(self):
        return [call for call in self.calls if call["method"] == "GET"]

    def open(self, request, timeout=None):
        if isinstance(request, urllib.request.Request):
            body = json.loads(request.data.decode("utf-8")) if request.data else None
            self.calls.append({"method": request.get_method(), "url": request.full_url,
                               "body": body,
                               "headers": {k.lower(): v for k, v in request.header_items()},
                               "timeout": timeout})
        else:
            self.calls.append({"method": "GET", "url": request, "body": None,
                               "headers": {}, "timeout": timeout})
        self.clock.now += self.seconds_per_call
        item = self.script.pop(0)
        if callable(item) and not isinstance(item, BaseException):
            item = item()
        if isinstance(item, BaseException):
            raise item
        if isinstance(item, bytes):
            return io.BytesIO(item)
        return io.BytesIO(json.dumps(item).encode("utf-8"))


class HubWaitTests(unittest.TestCase):
    def run_script(self, script, max_seconds=1000.0, retry_seconds=120.0, step=100.0):
        clock = FakeClock()
        opener = ScriptedOpener(clock, script, step)
        code, payload = hub_wait.wait_until_settled(
            URL, max_seconds, retry_seconds, opener=opener, clock=clock, sleep=clock.sleep)
        return code, payload, opener

    def test_loops_while_waiting_and_returns_the_first_other_state(self):
        code, payload, opener = self.run_script(
            [{"state": "waiting"}, {"state": "waiting"}, {"state": "ask", "requests": [{"request_id": "r1"}]}])
        self.assertEqual(code, 0)
        self.assertEqual(payload["requests"][0]["request_id"], "r1")
        self.assertEqual(len(opener.urls), 3)
        self.assertTrue(opener.urls[0][0].startswith(URL + "?timeout="))

    def test_cap_exits_2_with_the_last_waiting_payload(self):
        code, payload, opener = self.run_script([{"state": "waiting", "n": i} for i in range(5)],
                                                max_seconds=250)
        self.assertEqual(code, 2)
        self.assertEqual(payload["state"], "waiting")
        self.assertLessEqual(opener.urls[-1][1], 300 + 30)
        # The last poll asks the hub to hold no longer than the time left.
        self.assertIn("timeout=50", opener.urls[-1][0])

    def test_http_error_exits_3_at_once(self):
        err = urllib.error.HTTPError(URL, 404, "Not Found", {}, io.BytesIO(b'{"detail":"unknown handle"}'))
        code, payload, _ = self.run_script([err])
        self.assertEqual(code, 3)
        self.assertEqual(payload["http_status"], 404)
        self.assertIn("unknown handle", payload["detail"])

    def test_a_restarting_hub_503_is_retried_until_the_answer(self):
        restarting = urllib.error.HTTPError(
            URL, 503, "Service Unavailable", {"Retry-After": "1"},
            io.BytesIO('{"detail":"Hub 正在重启"}'.encode("utf-8")))
        code, payload, opener = self.run_script(
            [restarting, restarting, {"state": "done", "results": []}], retry_seconds=120, step=1.0)
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        self.assertEqual(len(opener.urls), 3, "each 503 is retried, never settled as a failure")

    def test_the_retry_after_header_is_honoured_but_capped(self):
        clock = FakeClock()
        clock.now = 0.0
        slow = urllib.error.HTTPError(URL, 429, "Too Many Requests", {"Retry-After": "60"},
                                      io.BytesIO(b"{}"))
        sleeps = []
        original = clock.sleep

        def sleep(seconds):
            sleeps.append(seconds)
            original(seconds)

        opener = ScriptedOpener(clock, [slow, {"state": "done", "results": []}], 0.0)
        code, payload = hub_wait.wait_until_settled(URL, 1000.0, 120.0, opener=opener,
                                                    clock=clock, sleep=sleep)
        self.assertEqual((code, payload["state"]), (0, "done"))
        self.assertEqual(sleeps, [hub_wait.RETRY_AFTER_CAP_SEC], "a 60 s Retry-After is capped at 5")

    def test_a_503_that_outlasts_the_retry_budget_exits_3(self):
        def restarting():
            return urllib.error.HTTPError(URL, 503, "Service Unavailable", {},
                                          io.BytesIO('{"detail":"Hub 正在恢复会话"}'.encode("utf-8")))
        code, payload, _ = self.run_script([restarting] * 50, retry_seconds=4, step=1.0)
        self.assertEqual(code, 3)
        self.assertEqual(payload["http_status"], 503)
        self.assertIn("Hub 正在恢复会话", payload["detail"])

    def test_a_superseded_poll_is_retried_until_the_answer(self):
        code, payload, opener = self.run_script(
            [{"state": "superseded", "wait_handle": "wh_abc"},
             {"state": "done", "results": []}], retry_seconds=120, step=1.0)
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        self.assertEqual(len(opener.urls), 2)

    def test_a_superseded_answer_that_never_settles_exits_3(self):
        code, payload, _ = self.run_script([{"state": "superseded"}] * 50,
                                           retry_seconds=5, step=1.0)
        self.assertEqual(code, 3)
        self.assertIn("superseded", payload["detail"])

    def test_a_hub_restarting_answer_keeps_waiting(self):
        code, payload, opener = self.run_script(
            [{"state": "waiting", "wait_handle": "wh_abc", "hub_restarting": True},
             {"state": "waiting"},
             {"state": "done", "results": []}])
        self.assertEqual((code, payload["state"]), (0, "done"))
        self.assertEqual(len(opener.urls), 3)

    def test_a_real_failure_still_exits_0_at_once(self):
        code, payload, opener = self.run_script(
            [{"state": "failed", "errors": [{"type": "restart_resume_failed"}]}])
        self.assertEqual(code, 0, "a failure the hub decided is the answer, not an error to retry")
        self.assertEqual(payload["errors"][0]["type"], "restart_resume_failed")
        self.assertEqual(len(opener.urls), 1)

    def test_refused_connection_is_retried_then_succeeds(self):
        refused = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        code, payload, _ = self.run_script([refused, refused, {"state": "done", "results": []}], step=1.0)
        self.assertEqual((code, payload["state"]), (0, "done"))

    def test_hub_unreachable_past_the_retry_window_exits_3(self):
        refused = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        code, payload, _ = self.run_script([refused] * 50, retry_seconds=20, step=1.0)
        self.assertEqual(code, 3)
        self.assertIn("unreachable", payload["detail"])

    def test_a_cut_or_garbled_answer_is_retried_not_a_crash(self):
        import http.client
        cut = http.client.IncompleteRead(b'{"state": "do')
        script = [cut, b"<html>proxy</html>", bytes([0xFF, 0xFE]), b"[1, 2]", {"state": "done", "results": []}]
        code, payload, _ = self.run_script(script, step=1.0)
        self.assertEqual((code, payload["state"]), (0, "done"))
        code, payload, _ = self.run_script([b"not json"] * 50, retry_seconds=20, step=1.0)
        self.assertEqual(code, 3)
        self.assertIn("unreachable", payload["detail"])

    def test_target_forms(self):
        self.assertEqual(hub_wait.resolve_wait_url(URL + "/?timeout=5", "x"), URL)
        self.assertEqual(hub_wait.resolve_wait_url("wh_abc", "http://127.0.0.1:4444/"), URL)
        with self.assertRaises(ValueError):
            hub_wait.resolve_wait_url("abc", "http://127.0.0.1:4444")

    def test_real_http_round_trip(self):
        answers = [{"state": "waiting"}, {"state": "failed", "results": [{"session_id": "s"}]}]
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                body = json.dumps(answers.pop(0)).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/wait/wh_x"
            code, payload = hub_wait.wait_until_settled(url, 60, 5)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual((code, payload["state"]), (0, "failed"))
        self.assertEqual(len(seen), 2)
        self.assertTrue(seen[0].startswith("/api/wait/wh_x?timeout="))

    def test_guide_names_the_shipped_cli(self):
        self.assertTrue(HUB_WAIT_CLI.is_file())
        self.assertIn(str(HUB_WAIT_CLI), SERVER_INSTRUCTIONS)
        payload = (Path(__file__).parent / "desktop/portable/payload.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("tools/hub_wait.py", payload)


class RespondAndWaitTests(unittest.TestCase):
    """One command: answer, verify every receipt, then wait on the confirmed wait_url."""

    def run_main(self, argv, script):
        clock = FakeClock()
        transport = ScriptedTransport(clock, script)
        out = io.StringIO()
        with patch.object(hub_wait.urllib.request, "build_opener", lambda *a, **k: transport), \
                redirect_stdout(out):
            code = hub_wait.main(argv)
        return code, json.loads(out.getvalue()), transport

    def run_respond(self, argv, script, step=0.0):
        """respond_and_wait through the fake transport, with a frozen clock and a fake sleep."""
        clock = FakeClock()
        transport = ScriptedTransport(clock, script, step)
        args = hub_wait.main_parser().parse_args(argv)
        code, payload = hub_wait.respond_and_wait(
            transport, hub_wait.resolve_hub_base(args), hub_wait.build_respond_items(args),
            target=None, max_seconds=1000.0, retry_seconds=120.0, clock=clock, sleep=clock.sleep)
        return code, payload, transport

    def test_a_single_answer_is_posted_then_the_receipt_wait_url_is_waited_on(self):
        # The positional target is a DIFFERENT handle: the receipt must win.
        argv = [f"{HUB}/api/wait/wh_old", "--respond-session", "s1", "--request-id", "r1",
                "--decision", "approve", "--max-seconds", "30", "--retry-seconds", "5"]
        code, payload, transport = self.run_main(
            argv, [make_receipt(handle="wh_live"), {"state": "done", "results": [{"session_id": "s1"}]}])
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        posts, gets = transport.posts, transport.gets
        self.assertEqual(len(posts), 1, "exactly one answer is sent")
        self.assertEqual(posts[0]["url"], f"{HUB}/api/sessions/s1/respond")
        self.assertEqual(posts[0]["body"],
                         {"request_id": "r1", "decision": "approve", "agent_entry": True})
        self.assertEqual(posts[0]["headers"].get("content-type"), "application/json")
        self.assertEqual(posts[0]["headers"].get("x-hub-agent-entry"), "1")
        self.assertEqual(len(gets), 1, "one wait, on the receipt's own handle")
        self.assertTrue(gets[0]["url"].startswith(f"{HUB}/api/wait/wh_live?timeout="), gets[0]["url"])
        self.assertNotIn("wh_old", gets[0]["url"], "the positional target is not the confirmed handle")

    def test_an_unconfirmed_receipt_still_waits_without_resending(self):
        receipt = make_receipt(handle="wh_u", response_state="unconfirmed")
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--option-index", "2"],
            [receipt, {"state": "ask", "requests": [{"request_id": "r2"}]}])
        self.assertEqual((code, payload["state"]), (0, "ask"), payload)
        self.assertEqual(len(transport.posts), 1, "an accepted unconfirmed answer is never resent")
        self.assertEqual(transport.posts[0]["body"],
                         {"request_id": "r1", "option_index": 2, "agent_entry": True})
        self.assertEqual(len(transport.gets), 1)
        self.assertIn("/api/wait/wh_u?", transport.gets[0]["url"])

    def test_a_bare_answer_approve_is_refused_by_the_principle_gate(self):
        # `--answer approve` is free text on the wire, but the hub routes it through the same
        # responder as `--decision approve`; the gate's 400 must reach the caller, and no waiter
        # may start on an answer that pressed nothing (P0-1).
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--answer", "approve"],
            [http_error(400, '{"error":"principle_required","message":"give approval_principle"}')])
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["state"], "respond_error")
        self.assertEqual(transport.posts[0]["body"],
                         {"request_id": "r1", "answer": "approve", "agent_entry": True})
        self.assertIn("principle_required", payload["responses"][0]["error"])
        self.assertEqual(transport.gets, [])

    def test_a_rejected_receipt_never_starts_the_waiter(self):
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--answer", "hello"],
            [make_receipt(accepted=False, handle="wh_rej")])
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["state"], "respond_error")
        self.assertEqual(payload["responses"][0]["ok"], False)
        self.assertIn("not accepted", payload["responses"][0]["error"])
        self.assertEqual(payload["wait_urls"], [])
        self.assertEqual(transport.gets, [], "a rejected answer must not be waited on")

    def test_an_http_error_never_starts_the_waiter_and_is_not_ambiguous(self):
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--decision", "deny"],
            [http_error(500, '{"detail":"boom"}')])
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["state"], "respond_error")
        entry = payload["responses"][0]
        self.assertEqual((entry["ok"], entry["http_status"], entry["ambiguous"]), (False, 500, False))
        self.assertIn("boom", entry["error"])
        self.assertEqual(len(transport.posts), 1, "a 500 is reported, never replayed")
        self.assertEqual(transport.gets, [])

    def test_a_cut_mid_flight_is_ambiguous_and_never_replayed(self):
        import http.client
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--decision", "approve"],
            [http.client.IncompleteRead(b'{"accepted": tru')])
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["state"], "respond_error")
        entry = payload["responses"][0]
        self.assertEqual((entry["ok"], entry["ambiguous"]), (False, True))
        self.assertEqual(len(transport.posts), 1, "an unknown outcome is never replayed")
        self.assertEqual(transport.gets, [], "the waiter is not started on an unconfirmed handle")

    def test_a_refused_connection_is_not_ambiguous(self):
        refused = urllib.error.URLError(ConnectionRefusedError(10061, "refused"))
        code, payload, transport = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--decision", "approve"], [refused])
        self.assertEqual(code, 3, payload)
        entry = payload["responses"][0]
        self.assertEqual((entry["ok"], entry["ambiguous"]), (False, False))
        self.assertEqual(transport.gets, [])

    def test_a_timeout_with_an_unknown_outcome_is_ambiguous(self):
        cut = urllib.error.URLError(TimeoutError("timed out"))
        code, payload, _ = self.run_respond(
            ["--respond-session", "s1", "--request-id", "r1", "--decision", "approve"], [cut])
        self.assertEqual(code, 3, payload)
        self.assertTrue(payload["responses"][0]["ambiguous"])

    def test_a_batch_sharing_one_handle_waits_immediately(self):
        directory = tempfile.TemporaryDirectory(prefix="hub-wait-batch-")
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "answers.json"
        path.write_text(json.dumps([
            {"session_id": "s1", "request_id": "r1", "decision": "approve"},
            {"session_id": "s2", "request_id": "r2", "answer": "go ahead"},
        ]), encoding="utf-8")
        code, payload, transport = self.run_respond(
            ["--respond-file", str(path)],
            [make_receipt(handle="wh_shared"), make_receipt(handle="wh_shared"),
             {"state": "done", "results": []}])
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        self.assertEqual([post["url"] for post in transport.posts],
                         [f"{HUB}/api/sessions/s1/respond", f"{HUB}/api/sessions/s2/respond"])
        self.assertEqual(transport.posts[1]["body"],
                         {"request_id": "r2", "answer": "go ahead", "agent_entry": True})
        self.assertEqual(len(transport.gets), 1)
        self.assertIn("/api/wait/wh_shared?", transport.gets[0]["url"])

    def test_a_batch_read_from_stdin_uses_the_same_shapes(self):
        payload = json.dumps({"responses": [{"session_id": "s1", "request_id": "r1", "decision": "deny"}]})
        clock = FakeClock()
        transport = ScriptedTransport(clock, [make_receipt(handle="wh_stdin"), {"state": "done"}])
        with patch.object(sys, "stdin", io.StringIO(payload)):
            code, body = hub_wait.respond_and_wait(
                transport, HUB,
                hub_wait.parse_respond_payload(hub_wait.read_respond_file("-")),
                max_seconds=1000.0, retry_seconds=120.0, clock=clock, sleep=clock.sleep)
        self.assertEqual((code, body["state"]), (0, "done"), body)
        self.assertEqual([post["body"] for post in transport.posts],
                         [{"request_id": "r1", "decision": "deny", "agent_entry": True}])

    def test_a_batch_with_one_failure_keeps_the_good_entries_and_starts_no_waiter(self):
        code, payload, transport = self.run_respond(
            ["--respond-json", json.dumps([
                {"session_id": "s1", "request_id": "r1", "decision": "approve"},
                {"session_id": "s2", "request_id": "r2", "decision": "deny"},
            ])],
            [make_receipt(handle="wh_good"), http_error(404, '{"detail":"unknown request"}')])
        self.assertEqual(code, 3, payload)
        self.assertEqual(payload["state"], "respond_error")
        self.assertEqual([entry["ok"] for entry in payload["responses"]], [True, False])
        self.assertEqual(payload["wait_handles"], ["wh_good"], "the confirmed handle is kept, not dropped")
        self.assertEqual(payload["wait_urls"], [f"{HUB}/api/wait/wh_good"])
        self.assertEqual(transport.gets, [], "one failure must leave no waiter running")

    def test_a_batch_across_two_handles_reports_both_and_starts_no_waiter(self):
        code, payload, transport = self.run_respond(
            ["--respond-json", json.dumps([
                {"session_id": "s1", "request_id": "r1", "decision": "approve"},
                {"session_id": "s2", "request_id": "r2", "decision": "deny"},
            ])], [make_receipt(handle="wh_a"), make_receipt(handle="wh_b")])
        self.assertEqual((code, payload["state"]), (0, "responded_multiple_handles"), payload)
        self.assertEqual(payload["wait_handles"], ["wh_a", "wh_b"])
        self.assertEqual(payload["wait_urls"], [f"{HUB}/api/wait/wh_a", f"{HUB}/api/wait/wh_b"])
        self.assertTrue(all(entry["ok"] for entry in payload["responses"]))
        self.assertEqual(transport.gets, [], "several handles need one waiter each, not this one")

    def test_cli_validation_refuses_half_answers(self):
        cases = [
            (["--respond-session", "s1", "--decision", "approve"], "request_id is required"),
            (["--respond-session", "s1", "--request-id", "r1"], "at least one of decision"),
            (["--respond-session", "s1", "--request-id", "r1", "--decision", "  "], "non-empty"),
            (["--respond-session", "s1", "--request-id", "r1", "--decision", "approve",
              "--respond-json", "[]"], "cannot be combined"),
            (["--respond-json", "[]", "--respond-file", "-"], "not both"),
            (["--request-id", "r1", "--decision", "approve"], "need --respond-session"),
            (["--respond-json", json.dumps([{"session_id": "s1", "request_id": "r1",
                                             "decision": "approve"}] * 51)], "at most 50"),
            (["--respond-json", "[1]" ], "must be a JSON object"),
            (["--respond-json", "{oops"], "not valid JSON"),
        ]
        for argv, fragment in cases:
            with self.subTest(argv=argv):
                code, payload, transport = self.run_main(argv, [])
                self.assertEqual(code, 3, payload)
                self.assertEqual(payload["state"], "error")
                self.assertIn(fragment, payload["detail"])
                self.assertEqual(transport.calls, [], "nothing is sent before the flags validate")

    def test_wait_only_mode_still_needs_a_target(self):
        code, payload, _ = self.run_main([], [])
        self.assertEqual(code, 3)
        self.assertIn("wait_url", payload["detail"])

    def test_hub_is_derived_from_a_positional_wait_url(self):
        namespace = hub_wait.main_parser().parse_args(["https://hub.example.com:9443/api/wait/wh_abc?v=1"])
        self.assertEqual(hub_wait.resolve_hub_base(namespace), "https://hub.example.com:9443")
        namespace = hub_wait.main_parser().parse_args(["wh_abc"])
        self.assertEqual(hub_wait.resolve_hub_base(namespace), hub_wait.DEFAULT_HUB)
        namespace = hub_wait.main_parser().parse_args(
            ["wh_abc", "--hub", "http://127.0.0.1:5000"])
        self.assertEqual(hub_wait.resolve_hub_base(namespace), "http://127.0.0.1:5000")
        namespace = hub_wait.main_parser().parse_args(["--respond-session", "s1", "--request-id", "r1",
                                                       "--decision", "approve"])
        self.assertEqual(hub_wait.resolve_hub_base(namespace), hub_wait.DEFAULT_HUB)

    def test_child_session_ids_are_percent_encoded_on_the_path(self):
        code, payload, transport = self.run_respond(
            ["--respond-session", "s 1/x", "--request-id", "r1", "--decision", "approve"],
            [make_receipt(handle="wh_enc"), {"state": "done"}])
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        self.assertEqual(transport.posts[0]["url"], f"{HUB}/api/sessions/s%201%2Fx/respond")

    def test_real_http_respond_then_wait_round_trip(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                seen.append(("POST", self.path, body))
                answer = make_receipt(handle="wh_live", url=None)
                answer["wait_url"] = f"http://127.0.0.1:{self.server.server_port}/api/wait/wh_live"
                self._json(answer)

            def do_GET(self):
                seen.append(("GET", self.path, None))
                self._json({"state": "done", "results": [{"session_id": "s1", "outcome": "ok"}]})

            def _json(self, payload):
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            hub_base = f"http://127.0.0.1:{server.server_port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            code, payload = hub_wait.respond_and_wait(
                opener, hub_base, [{"session_id": "s1", "request_id": "r1", "decision": "approve"}],
                max_seconds=60, retry_seconds=5)
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual((code, payload["state"]), (0, "done"), payload)
        self.assertEqual(seen[0][:2], ("POST", "/api/sessions/s1/respond"))
        self.assertEqual(seen[0][2],
                         {"request_id": "r1", "decision": "approve", "agent_entry": True})
        self.assertEqual(seen[1][0], "GET")
        self.assertTrue(seen[1][1].startswith("/api/wait/wh_live?timeout="), seen[1][1])


class SmartWaitCliTests(unittest.TestCase):
    """Auto re-wait, liveness stall/hard cap, multi-handle, blocker watches and respond idempotency."""

    def setUp(self):
        self.hub = MockHubServer().start()
        self.addCleanup(self.hub.stop)
        self.hub.session_provider = lambda call_no: {"active_sessions": []}

    def run_cli(self, *args, timeout=15):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        )

    def live_waiter_threads(self):
        return [thread.name for thread in threading.enumerate()
                if thread.name.startswith("hub-wait") and thread.is_alive()]

    def test_internal_rewait_keeps_waiting_while_sessions_progress_then_settles(self):
        url = f"{self.hub.base_url}/api/wait/wh_progress"
        first_poll = {"at": None}

        def wait_progress(count):
            if first_poll["at"] is None:
                first_poll["at"] = time.monotonic()
            if time.monotonic() - first_poll["at"] >= 0.6:
                return 200, {"state": "done", "session_id": "sess-1",
                             "results": [{"session_id": "sess-1"}]}, 0.02
            return 200, {"state": "waiting"}, 0.05

        self.hub.wait_behaviors["wh_progress"] = wait_progress

        def sessions(call_no):
            # Real HTTP /api/sessions shape: sessions + last_output_at + wait_handle auto-discovery.
            return {"sessions": [{
                "session_id": "sess-1", "status": "running", "step_count": call_no,
                "last_output_at": 1000 + call_no, "current_activity": f"step {call_no}",
                "wait_handle": "wh_progress",
            }]}

        self.hub.session_provider = sessions
        proc = self.run_cli(url, "--slice-seconds", "0.15", "--stall-seconds", "0.5",
                            "--hard-cap-seconds", "6", "--poll-seconds", "0.2")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "done")
        self.assertEqual(payload["session_id"], "sess-1")
        self.assertGreaterEqual(self.hub.session_calls, 3,
                                "internal re-wait crossed slices with silent liveness checks")
        self.assertGreaterEqual(self.hub.wait_calls.get("wh_progress", 0), 3)

    def test_stall_detected_exits_4(self):
        url = f"{self.hub.base_url}/api/wait/wh_stall"
        self.hub.wait_behaviors["wh_stall"] = lambda count: (200, {"state": "waiting"}, 0.05)
        self.hub.session_provider = lambda call_no: {
            "active_sessions": [{
                "session_id": "sess-1", "status": "running", "step_count": 7,
                "updated_at": 1000, "current_activity": "frozen", "wait_handle": "wh_stall",
            }]
        }
        proc = self.run_cli(url, "--sessions", "sess-1", "--slice-seconds", "0.1",
                            "--liveness-interval", "0.1", "--stall-seconds", "0.35",
                            "--hard-cap-seconds", "6", "--poll-seconds", "0.2")
        self.assertEqual(proc.returncode, 4, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "stall_detected")
        self.assertEqual(payload["wait_urls"], [url])
        self.assertIn("sess-1", payload["tracked_sessions"])
        self.assertGreaterEqual(payload["stalled_seconds"], 0.3)

    def test_hard_cap_reached_exits_5(self):
        url = f"{self.hub.base_url}/api/wait/wh_cap"
        self.hub.wait_behaviors["wh_cap"] = lambda count: (200, {"state": "waiting"}, 0.05)
        proc = self.run_cli(url, "--slice-seconds", "0.1", "--stall-seconds", "100",
                            "--hard-cap-seconds", "0.45", "--poll-seconds", "0.2")
        self.assertEqual(proc.returncode, 5, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "hard_cap_reached")
        self.assertEqual(payload["wait_urls"], [url])
        self.assertGreaterEqual(payload["elapsed_seconds"], 0.4)

    def test_multi_handle_first_settled_reports_other_urls_and_stops_pollers(self):
        url_a = f"{self.hub.base_url}/api/wait/wh_a"
        url_b = f"{self.hub.base_url}/api/wait/wh_b"
        self.hub.wait_behaviors["wh_a"] = lambda count: (200, {"state": "waiting"}, 0.2)

        def wait_b(count):
            if count >= 2:
                return 200, {"state": "done", "session_id": "sess-b"}, 0.02
            return 200, {"state": "waiting"}, 0.02

        self.hub.wait_behaviors["wh_b"] = wait_b
        out = io.StringIO()
        started = time.monotonic()
        with redirect_stdout(out):
            code = hub_wait.main([
                "wh_a", "wh_b", "--hub", self.hub.base_url,
                "--poll-seconds", "0.2", "--slice-seconds", "5", "--hard-cap-seconds", "5",
            ])
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "done")
        self.assertEqual(payload["session_id"], "sess-b")
        self.assertEqual(payload["wait_url"], url_b)
        self.assertEqual(payload["other_wait_urls"], [url_a])
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.live_waiter_threads(), [])

    def test_watch_absent_wakes_alongside_handle_and_stops_pollers(self):
        directory = tempfile.TemporaryDirectory(prefix="hub-wait-absent-")
        self.addCleanup(directory.cleanup)
        lock_path = Path(directory.name) / "lock"
        lock_path.write_text("held", encoding="utf-8")
        url = f"{self.hub.base_url}/api/wait/wh_hold"
        self.hub.wait_behaviors["wh_hold"] = lambda count: (200, {"state": "waiting"}, 0.2)

        def release():
            time.sleep(0.3)
            lock_path.unlink(missing_ok=True)

        threading.Thread(target=release, daemon=True).start()
        out = io.StringIO()
        started = time.monotonic()
        with redirect_stdout(out):
            code = hub_wait.main([
                url, "--hub", self.hub.base_url, "--poll-seconds", "0.2",
                "--slice-seconds", "5", "--hard-cap-seconds", "5",
                "--watch-absent", str(lock_path), "--watch-poll-seconds", "0.05",
            ])
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "blocker_cleared")
        self.assertEqual(payload["kind"], "path_absent")
        self.assertEqual(payload["path"], str(lock_path))
        self.assertEqual(payload["other_wait_urls"], [url])
        self.assertLess(elapsed, 2.0)
        self.assertEqual(self.live_waiter_threads(), [])

    def test_watch_exists_standalone_wakes_without_a_wait_url(self):
        directory = tempfile.TemporaryDirectory(prefix="hub-wait-exists-")
        self.addCleanup(directory.cleanup)
        target = Path(directory.name) / "ready.flag"

        def create():
            time.sleep(0.25)
            target.write_text("ready", encoding="utf-8")

        threading.Thread(target=create, daemon=True).start()
        out = io.StringIO()
        with redirect_stdout(out):
            code = hub_wait.main([
                "--watch-exists", str(target), "--watch-poll-seconds", "0.05",
                "--hard-cap-seconds", "5",
            ])
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "blocker_cleared")
        self.assertEqual(payload["kind"], "path_exists")
        self.assertEqual(payload["path"], str(target))
        self.assertNotIn("other_wait_urls", payload)
        self.assertEqual(self.live_waiter_threads(), [])

    def test_watch_cmd_wakes_alongside_handle_and_runs_hidden(self):
        directory = tempfile.TemporaryDirectory(prefix="hub-wait-cmd-")
        self.addCleanup(directory.cleanup)
        marker = Path(directory.name) / "clear.flag"
        probe = Path(directory.name) / "probe.py"
        probe.write_text("import os, sys\nsys.exit(0 if os.path.exists(sys.argv[1]) else 1)\n",
                         encoding="utf-8")
        cmd = f'"{sys.executable}" "{probe}" "{marker}"'
        url = f"{self.hub.base_url}/api/wait/wh_cmd"
        self.hub.wait_behaviors["wh_cmd"] = lambda count: (200, {"state": "waiting"}, 0.2)

        def create():
            time.sleep(0.3)
            marker.write_text("go", encoding="utf-8")

        threading.Thread(target=create, daemon=True).start()
        out = io.StringIO()
        started = time.monotonic()
        with redirect_stdout(out):
            code = hub_wait.main([
                url, "--hub", self.hub.base_url, "--poll-seconds", "0.2",
                "--slice-seconds", "5", "--hard-cap-seconds", "5",
                "--watch-cmd", cmd, "--watch-poll-seconds", "0.05",
            ])
        elapsed = time.monotonic() - started
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "blocker_cleared")
        self.assertEqual(payload["kind"], "cmd_zero")
        self.assertEqual(payload["cmd"], cmd)
        self.assertEqual(payload["other_wait_urls"], [url])
        self.assertLess(elapsed, 4.0)
        self.assertEqual(self.live_waiter_threads(), [])

    def test_respond_and_wait_posts_once_across_internal_rewait(self):
        self.hub.respond_receipt = lambda: {
            "accepted": True, "session_id": "s1", "turn_id": "turn-1",
            "wait_handle": "wh_r", "wait_url": f"{self.hub.base_url}/api/wait/wh_r",
            "response": {"resolved_request_id": "r1", "approval_action": "approve"},
        }
        first_poll = {"at": None}

        def wait_r(count):
            if first_poll["at"] is None:
                first_poll["at"] = time.monotonic()
            if time.monotonic() - first_poll["at"] >= 0.45:
                return 200, {"state": "done",
                             "results": [{"session_id": "s1", "outcome": "answered"}]}, 0.02
            return 200, {"state": "waiting"}, 0.05

        self.hub.wait_behaviors["wh_r"] = wait_r
        self.hub.session_provider = lambda call_no: {
            "active_sessions": [{
                "session_id": "s1", "status": "running", "step_count": call_no,
                "updated_at": 2000 + call_no, "current_activity": f"work {call_no}",
            }]
        }
        proc = self.run_cli(
            "--respond-session", "s1", "--request-id", "r1", "--decision", "approve",
            "--hub", self.hub.base_url, "--slice-seconds", "0.1",
            "--stall-seconds", "5", "--hard-cap-seconds", "6", "--poll-seconds", "0.2",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "done")
        self.assertEqual(len(self.hub.post_calls), 1,
                         "respond must execute exactly once across internal re-waits")
        self.assertEqual(self.hub.post_calls[0]["path"], "/api/sessions/s1/respond")
        self.assertEqual(self.hub.post_calls[0]["body"],
                         {"request_id": "r1", "decision": "approve", "agent_entry": True})
        self.assertGreaterEqual(self.hub.wait_calls.get("wh_r", 0), 3)

    def test_smart_respond_through_scripted_transport_posts_once(self):
        clock = FakeClock()
        transport = ScriptedTransport(clock, [
            make_receipt(handle="wh_smart"),
            {"state": "waiting"},
            {"state": "done", "results": [{"session_id": "s1", "outcome": "answered"}]},
        ])
        out = io.StringIO()
        with patch.object(hub_wait.urllib.request, "build_opener", lambda *a, **k: transport), \
                redirect_stdout(out):
            code = hub_wait.main(["--respond-session", "s1", "--request-id", "r1",
                                  "--decision", "approve"])
        self.assertEqual(code, 0, out.getvalue())
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["state"], "done")
        self.assertEqual(len(transport.posts), 1, "the answer is never replayed by re-waits")
        self.assertEqual(transport.posts[0]["body"],
                         {"request_id": "r1", "decision": "approve", "agent_entry": True})
        wait_gets = [call["url"] for call in transport.gets if "/api/wait/" in call["url"]]
        self.assertEqual(len(wait_gets), 2, transport.gets)
        self.assertTrue(all(url.startswith(f"{HUB}/api/wait/wh_smart?timeout=") for url in wait_gets))

    def test_respond_error_in_smart_mode_posts_once_and_starts_no_waiter(self):
        self.hub.respond_receipt = (400, {"error": "principle_required",
                                          "message": "give approval_principle"})
        proc = self.run_cli(
            "--respond-session", "s1", "--request-id", "r1", "--answer", "approve",
            "--hub", self.hub.base_url, "--hard-cap-seconds", "5",
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "respond_error")
        self.assertEqual(len(self.hub.post_calls), 1)
        self.assertEqual(self.hub.wait_calls, {})

    def test_explicit_max_seconds_keeps_legacy_single_window_exit_2(self):
        url = f"{self.hub.base_url}/api/wait/wh_legacy"
        self.hub.wait_behaviors["wh_legacy"] = lambda count: (200, {"state": "waiting"}, 0.05)
        proc = self.run_cli(url, "--hub", self.hub.base_url, "--max-seconds", "1",
                            "--retry-seconds", "5", timeout=10)
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "waiting")

    def test_deny_reason_flag_works_standalone_with_decision_and_in_respond_json(self):
        # Standalone --deny-reason and --decision deny --deny-reason both forward deny_reason.
        clock = FakeClock()
        transport = ScriptedTransport(clock, [
            make_receipt(handle="wh_dr1"),
            {"state": "done", "results": [{"session_id": "s1", "outcome": "answered"}]},
        ])
        out = io.StringIO()
        with patch.object(hub_wait.urllib.request, "build_opener", lambda *a, **k: transport), \
                redirect_stdout(out):
            code = hub_wait.main([
                "--respond-session", "s1", "--request-id", "r1",
                "--deny-reason", "不要删文件，改用只读排查",
            ])
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(transport.posts[0]["body"], {
            "request_id": "r1",
            "deny_reason": "不要删文件，改用只读排查",
            "agent_entry": True,
        })

        # Combined with --decision deny + --respond-json shape.
        parsed_json = hub_wait.parse_respond_payload(json.dumps({
            "session_id": "s2", "request_id": "r2", "decision": "deny",
            "deny_reason": "先别推远程，先跑完本地测试",
        }))
        self.assertEqual(parsed_json, [{
            "session_id": "s2", "request_id": "r2", "decision": "deny",
            "deny_reason": "先别推远程，先跑完本地测试",
        }])

        # A bare deny rejected by the hub with 400 deny_reason_required exits 3 without waiting.
        self.hub.respond_receipt = (400, {
            "error": "deny_reason_required",
            "code": "deny_reason_required",
            "reason_code": "deny_reason_required",
            "detail": "missing_or_filler_deny_reason",
            "message": "deny_reason_required: 拒绝审批请求必须填写具体的拒绝原因",
        })
        proc = self.run_cli(
            "--respond-session", "s1", "--request-id", "r1", "--decision", "deny",
            "--hub", self.hub.base_url, "--hard-cap-seconds", "5",
        )
        self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["state"], "respond_error")
        err_body = json.loads(payload["responses"][0]["error"])
        self.assertEqual(err_body["error"], "deny_reason_required")
        self.assertEqual(err_body["code"], "deny_reason_required")
        self.assertEqual(err_body["reason_code"], "deny_reason_required")
        self.assertEqual(self.hub.wait_calls, {})


if __name__ == "__main__":
    unittest.main()
