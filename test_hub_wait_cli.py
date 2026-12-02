"""tools/hub_wait.py: loops the wait_url while waiting, exits 0 / 2 / 3.

The second half covers the sequential respond-and-wait fast path: answer, verify every receipt, and
only then wait on the confirmed wait_url.
"""
import io
import json
import sys
import tempfile
import threading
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


if __name__ == "__main__":
    unittest.main()
