"""Unit tests for `codex_daemon_client`, with no daemon, socket, or AF_UNIX anywhere.

Every transport here is a fake: frames are fed as bytes, JSON-RPC messages as dicts. That is
enough to hold the parts that are easy to get wrong 鈥?masking, extended lengths, fragmentation,
notification bookkeeping, and "did we really stop the turn?" 鈥?to a precise answer.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import queue
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import codex_daemon_client as cdc


# --------------------------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------------------------


class FakeSocket:
    """A duck-typed blocking socket: inbound bytes in, sent bytes recorded."""

    def __init__(self, inbound=b"", *, empty_means_closed=True):
        self.inbound = bytearray(inbound)
        self.outbound = bytearray()
        self.closed = False
        self.timeout = None
        self._empty_means_closed = empty_means_closed

    def settimeout(self, seconds):
        self.timeout = seconds

    def sendall(self, data):
        if self.closed:
            raise OSError("socket is closed")
        self.outbound.extend(bytes(data))

    def recv(self, size):
        if not self.inbound:
            if self._empty_means_closed:
                return b""
            raise socket.timeout()
        chunk = bytes(self.inbound[:size])
        del self.inbound[:size]
        return chunk

    def close(self):
        self.closed = True


class WinSocketPollingTests(unittest.TestCase):
    def test_poll_timeout_keeps_socket_available_for_later_reads(self):
        winsock = Mock()
        adapter = cdc._WinSocketAdapter(42, winsock)
        adapter.settimeout(0.25)
        winsock.recv.side_effect = lambda _handle, buffer, _size, _flags: (
            setattr(buffer, "value", b"hello") or 5
        )

        with patch.object(cdc.select, "select", side_effect=[([], [], []), ([42], [], [])]) as poll:
            with self.assertRaises(TimeoutError):
                adapter.recv(100)
            winsock.recv.assert_not_called()
            self.assertEqual(adapter.recv(100), b"hello")
        poll.assert_called_with([42], [], [], 0.25)
        winsock.setsockopt.assert_called_once_with(42, 0xFFFF, adapter.SO_SNDTIMEO,
                                                  struct.pack("<I", 250), 4)


class FakeDaemonTransport:
    """In-memory JSON-RPC channel whose server is a dict of method -> handler."""

    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})
        self.sent = []
        self.methods = []
        self.connect_calls = 0
        self._inbox = queue.Queue()
        self._closed = threading.Event()

    @property
    def rpc_methods(self):
        """Only requests (they carry an id), not notifications such as `initialized`."""
        return [payload["method"] for payload in self.sent if "id" in payload and "method" in payload]

    def params_of(self, method):
        for payload in payloads_for_method(self.sent, method):
            return payload.get("params") or {}
        raise AssertionError(f"no `{method}` request was sent")

    def connect(self):
        self.connect_calls += 1

    def send_json(self, payload):
        copied = json.loads(json.dumps(payload))
        self.sent.append(copied)
        if "method" not in copied:
            return
        self.methods.append(copied["method"])
        request_id = copied.get("id")
        handler = self.handlers.get(copied["method"])
        if handler is None:
            replies = [{"result": {}}]
        else:
            produced = handler(copied.get("params") or {})
            replies = produced if isinstance(produced, list) else [produced]
        for reply in replies:
            if reply is None:
                continue
            if "method" in reply and "id" not in reply:
                self.push(reply)
            elif request_id is None:
                self.push(reply)
            else:
                body = {"id": request_id}
                if "error" in reply:
                    body["error"] = reply["error"]
                else:
                    body["result"] = reply.get("result", {})
                self.push(body)

    def push(self, payload):
        self._inbox.put(dict(payload))

    def recv_json(self):
        while True:
            try:
                return self._inbox.get(timeout=0.02)
            except queue.Empty:
                if self._closed.is_set():
                    raise cdc.DaemonTransportClosed("fake transport closed")
                continue

    def close(self):
        self._closed.set()

    @property
    def is_closed(self):
        return self._closed.is_set()


def ok(result=None):
    return {"result": result if result is not None else {}}


def payloads_for_method(payloads, method):
    """The requests sent for one method, in order (notifications are excluded)."""
    return [
        payload
        for payload in payloads
        if payload.get("method") == method and "id" in payload
    ]


def error(message, code=-32602):
    return {"error": {"code": code, "message": message}}


def initialize_result(codex_home, *, user_agent="codex/0.172.0"):
    return ok({"codexHome": codex_home, "userAgent": user_agent})


class CompletedRun:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def capture_module_logs():
    """Collect every record the module logs, including DEBUG, until ``stop()`` is called."""

    logger = logging.getLogger("codex_daemon_client")
    handler = _LogCapture()
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    class _Captured:
        @property
        def records(self):
            return handler.records

        def text(self):
            return "\n".join(record.getMessage() for record in handler.records)

        def stop(self):
            logger.removeHandler(handler)
            logger.setLevel(previous_level)

    return _Captured()


def daemon_version_json(socket_path, *, status="running", cli="0.172.0", app_server="0.172.0"):
    return json.dumps(
        {
            "status": status,
            "backend": "pid",
            "managedCodexPath": "C:\\Users\\alice\\.codex\\packages/app-server-daemon/current/bin/codex.exe",
            "managedCodexVersion": "0.172.0",
            "socketPath": socket_path,
            "cliVersion": cli,
            "appServerVersion": app_server,
        }
    )


# A daemon that exited without cleaning up leaves its control socket behind: `daemon version` then
# fails while connecting, with plain-text stderr and no JSON on either stream (Codex CLI 0.173.0).
STALE_CONTROL_SOCKET_STDERR = (
    "Error: failed to connect to "
    "C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock\n\n"
    "Caused by:\n    No connection could be made because the target machine actively "
    "refused it. (os error 10061)"
)
REFUSED_CONTROL_SOCKET_STDERR = (
    "Error: failed to connect to "
    "/home/alice/.codex/app-server-control/app-server-control.sock\n\n"
    "Caused by:\n    Connection refused (os error 111)"
)
MISSING_CONTROL_SOCKET_STDERR = (
    "Error: failed to connect to "
    "/home/alice/.codex/app-server-control/app-server-control.sock\n\n"
    "Caused by:\n    No such file or directory (os error 2)"
)


# --------------------------------------------------------------------------------------------
# RFC 6455 framing
# --------------------------------------------------------------------------------------------


class WebSocketFrameTests(unittest.TestCase):
    def test_small_masked_frame_round_trips_and_is_masked(self):
        payload = b'{"id":1}'
        encoded = cdc.encode_ws_frame(payload, opcode=cdc.OPCODE_TEXT)
        self.assertEqual(encoded[0], 0x81)
        self.assertTrue(encoded[1] & 0x80)
        self.assertEqual(encoded[1] & 0x7F, len(payload))
        frame, consumed = cdc.decode_ws_frame(encoded)
        self.assertEqual((frame.opcode, frame.fin), (cdc.OPCODE_TEXT, True))
        self.assertEqual(frame.payload, payload)
        self.assertEqual(consumed, len(encoded))

    def test_unmasked_server_frame(self):
        payload = b"hello"
        encoded = cdc.encode_ws_frame(payload, mask=False)
        self.assertFalse(encoded[1] & 0x80)
        frame, consumed = cdc.decode_ws_frame(encoded)
        self.assertEqual(frame.payload, payload)
        self.assertEqual(consumed, 2 + len(payload))

    def test_126_extended_length(self):
        payload = bytes(range(200)) * 1
        encoded = cdc.encode_ws_frame(payload, mask=False)
        self.assertEqual(encoded[1] & 0x7F, 126)
        self.assertEqual(len(encoded), 2 + 2 + len(payload))
        frame, _ = cdc.decode_ws_frame(encoded)
        self.assertEqual(frame.payload, payload)

    def test_127_extended_length(self):
        payload = b"y" * 70000
        encoded = cdc.encode_ws_frame(payload)
        self.assertEqual(encoded[1] & 0x7F, 127)
        self.assertEqual(len(encoded), 2 + 8 + 4 + len(payload))
        frame, consumed = cdc.decode_ws_frame(encoded)
        self.assertEqual(frame.payload, payload)
        self.assertEqual(consumed, len(encoded))

    def test_fragmented_message_is_reassembled(self):
        buffer = cdc.WebSocketFrameBuffer()
        buffer.feed(cdc.encode_ws_frame(b"hel", fin=False))
        buffer.feed(cdc.encode_ws_frame(b"lo ", opcode=cdc.OPCODE_CONTINUATION, fin=False))
        buffer.feed(cdc.encode_ws_frame(b"there", opcode=cdc.OPCODE_CONTINUATION, fin=True))
        message = buffer.next_message()
        self.assertEqual(message.payload, b"hello there")
        self.assertEqual(message.opcode, cdc.OPCODE_TEXT)

    def test_partial_frame_is_pending_then_arrives(self):
        buffer = cdc.WebSocketFrameBuffer()
        encoded = cdc.encode_ws_frame(b'{"id":7}', mask=False)
        buffer.feed(encoded[:3])
        self.assertIsNone(buffer.next_message())
        buffer.feed(encoded[3:])
        message = buffer.next_message()
        self.assertEqual(json.loads(message.payload.decode()), {"id": 7})

    def test_ping_is_collected_for_answering(self):
        buffer = cdc.WebSocketFrameBuffer()
        buffer.feed(cdc.encode_ws_frame(b"hb", opcode=cdc.OPCODE_PING, mask=False))
        self.assertIsNone(buffer.next_message())
        self.assertEqual(buffer.take_pings(), [b"hb"])
        self.assertEqual(buffer.take_pings(), [])

    def test_close_frame_marks_the_buffer_closed(self):
        buffer = cdc.WebSocketFrameBuffer()
        buffer.feed(cdc.encode_ws_frame(b"\x03\xe8", opcode=cdc.OPCODE_CLOSE, mask=False))
        message = buffer.next_message()
        self.assertEqual(message.opcode, cdc.OPCODE_CLOSE)
        self.assertTrue(buffer.closed)
        self.assertEqual(buffer.close_payload, b"\x03\xe8")

    def test_incomplete_frame_is_reported(self):
        with self.assertRaises(cdc.IncompleteWebSocketFrame):
            cdc.decode_ws_frame(b"\x81")
        with self.assertRaises(cdc.IncompleteWebSocketFrame):
            cdc.decode_ws_frame(struct.pack(">BBH", 0x81, 126, 300))

    def test_continuation_without_start_is_a_protocol_error(self):
        buffer = cdc.WebSocketFrameBuffer()
        buffer.feed(cdc.encode_ws_frame(b"x", opcode=cdc.OPCODE_CONTINUATION, mask=False))
        with self.assertRaises(cdc.WebSocketProtocolError):
            buffer.next_message()


class TransportTests(unittest.TestCase):
    def make_transport(self, inbound=b""):
        sock = FakeSocket(inbound)
        transport = cdc.UnixWebSocketTransport("/tmp/control.sock", sock=sock, perform_handshake=False)
        return transport, sock

    def test_send_json_is_masked_text(self):
        transport, sock = self.make_transport()
        transport.send_json({"id": 1, "method": "initialize", "params": {}})
        frame, consumed = cdc.decode_ws_frame(bytes(sock.outbound))
        self.assertEqual(consumed, len(sock.outbound))
        self.assertEqual(frame.opcode, cdc.OPCODE_TEXT)
        self.assertEqual(json.loads(frame.payload.decode()), {"id": 1, "method": "initialize", "params": {}})

    def test_recv_json_returns_messages(self):
        payload = json.dumps({"id": 2, "result": {"ok": True}}).encode()
        transport, _ = self.make_transport(cdc.encode_ws_frame(payload, mask=False))
        self.assertEqual(transport.recv_json(), {"id": 2, "result": {"ok": True}})

    def test_ping_gets_a_pong_and_the_message_still_arrives(self):
        payload = json.dumps({"method": "turn/started", "params": {}}).encode()
        inbound = cdc.encode_ws_frame(b"ping!", opcode=cdc.OPCODE_PING, mask=False) + cdc.encode_ws_frame(
            payload, mask=False
        )
        transport, sock = self.make_transport(inbound)
        self.assertEqual(transport.recv_json()["method"], "turn/started")
        first, consumed = cdc.decode_ws_frame(bytes(sock.outbound))
        self.assertEqual(first.opcode, cdc.OPCODE_PONG)
        self.assertEqual(first.payload, b"ping!")
        self.assertEqual(consumed, len(sock.outbound))

    def test_close_frame_ends_the_transport(self):
        transport, _ = self.make_transport(cdc.encode_ws_frame(b"", opcode=cdc.OPCODE_CLOSE, mask=False))
        with self.assertRaises(cdc.DaemonTransportClosed):
            transport.recv_json()
        self.assertTrue(transport.is_closed)

    def test_empty_read_ends_the_transport(self):
        transport, _ = self.make_transport()
        with self.assertRaises(cdc.DaemonTransportClosed):
            transport.recv_json()

    def test_close_sends_a_close_frame_then_closes(self):
        transport, sock = self.make_transport()
        transport.close()
        frame, _ = cdc.decode_ws_frame(bytes(sock.outbound))
        self.assertEqual(frame.opcode, cdc.OPCODE_CLOSE)
        self.assertTrue(sock.closed)
        self.assertTrue(transport.is_closed)

    def test_send_after_close_is_refused(self):
        transport, _ = self.make_transport()
        transport.close()
        with self.assertRaises(cdc.DaemonTransportClosed):
            transport.send_json({"id": 1})


class HandshakeSocket(FakeSocket):
    """Answers the upgrade request with a real 101 response plus a first data frame."""

    def __init__(self, frame=b""):
        super().__init__()
        self.frame = frame
        self.answered = False

    def recv(self, size):
        if not self.answered:
            self.answered = True
            request = bytes(self.outbound).decode("latin-1")
            key = ""
            for line in request.split("\r\n"):
                name, _, value = line.partition(":")
                if name.strip().lower() == "sec-websocket-key":
                    key = value.strip()
            accept = base64.b64encode(
                hashlib.sha1((key + cdc.WEBSOCKET_GUID).encode("ascii")).digest()
            ).decode("ascii")
            self.inbound.extend(
                b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                b"Connection: Upgrade\r\n"
                + f"Sec-WebSocket-Accept: {accept}\r\n\r\n".encode("ascii")
                + self.frame
            )
        return super().recv(size)


class HandshakeTests(unittest.TestCase):
    def test_handshake_completes_and_the_first_frame_is_kept(self):
        payload = json.dumps({"method": "initialized", "params": {}}).encode()
        sock = HandshakeSocket(cdc.encode_ws_frame(payload, mask=False))
        transport = cdc.UnixWebSocketTransport("/tmp/control.sock", sock=sock)
        transport.connect()
        self.assertIn("Sec-WebSocket-Key:", bytes(sock.outbound).decode("latin-1"))
        self.assertEqual(transport.recv_json(), {"method": "initialized", "params": {}})
        transport.close()

    def test_a_silent_peer_times_out_the_handshake(self):
        sock = FakeSocket(empty_means_closed=False)
        transport = cdc.UnixWebSocketTransport("/tmp/control.sock", sock=sock, timeout_sec=0.2, recv_poll_sec=0.05)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            transport.connect()
        self.assertEqual(caught.exception.code, "handshake_timeout")

    def test_a_refused_upgrade_is_reported(self):
        class Refusing(FakeSocket):
            def recv(self, size):
                if not self.inbound:
                    self.inbound.extend(b"HTTP/1.1 404 Not Found\r\n\r\n")
                return super().recv(size)

        sock = Refusing()
        transport = cdc.UnixWebSocketTransport("/tmp/control.sock", sock=sock)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            transport.connect()
        self.assertEqual(caught.exception.code, "handshake_rejected")


# --------------------------------------------------------------------------------------------
# Paths and the lifecycle CLI
# --------------------------------------------------------------------------------------------


class PathTests(unittest.TestCase):
    def test_normalize_strips_extended_prefixes(self):
        self.assertTrue(cdc.codex_paths_equal("C:\\Users\\alice\\.codex", "\\\\?\\C:\\Users\\alice\\.codex"))
        normalized = cdc.normalize_codex_path("\\\\?\\C:\\Users\\alice\\.codex")
        self.assertNotIn("\\\\?\\", normalized)
        self.assertTrue(normalized.endswith(".codex"))
        self.assertEqual(
            cdc.normalize_codex_path("\\\\?\\C:\\Users\\alice\\.codex"),
            cdc.normalize_codex_path("C:\\Users\\alice\\.codex"),
        )
        self.assertTrue(
            cdc.codex_paths_equal("\\\\?\\UNC\\server\\share\\home", "\\\\server\\share\\home")
        )

    def test_windows_paths_compare_case_insensitively(self):
        if os.name != "nt":
            self.skipTest("case folding is a Windows rule")
        self.assertTrue(cdc.codex_paths_equal("C:\\Users\\Alice\\.codex", "c:\\users\\alice\\.CODEX"))

    def test_different_homes_are_not_equal(self):
        self.assertFalse(cdc.codex_paths_equal("C:\\Users\\alice\\.codex", "C:\\Users\\alice\\.codex-alt"))

    def test_format_remote_url(self):
        url = cdc.format_codex_remote_unix_url(
            "\\\\?\\C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock"
        )
        self.assertEqual(
            url, "unix://C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock"
        )
        self.assertEqual(cdc.format_codex_remote_unix_url(url), url)
        self.assertEqual(cdc.format_codex_remote_unix_url("/home/alice/.codex/x.sock"), "unix:///home/alice/.codex/x.sock")

    def test_format_remote_url_rejects_empty(self):
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            cdc.format_codex_remote_unix_url("")
        self.assertEqual(caught.exception.code, "socket_path_missing")

    def test_socket_belongs_to_home(self):
        self.assertTrue(
            cdc.socket_belongs_to_codex_home(
                "\\\\?\\C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock",
                "C:\\Users\\alice\\.codex",
            )
        )
        self.assertFalse(
            cdc.socket_belongs_to_codex_home(
                "C:\\Other\\.codex\\app-server-control\\app-server-control.sock", "C:\\Users\\alice\\.codex"
            )
        )


class DaemonLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.socket_path = os.path.join(self.temp.name, "app-server-control.sock")
        with open(self.socket_path, "wb") as handle:
            handle.write(b"")

    def test_inspect_parses_the_version_payload(self):
        completed = CompletedRun(stdout=daemon_version_json(self.socket_path))
        with patch.object(cdc.subprocess, "run", return_value=completed):
            info = cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(info.socket_path, self.socket_path)
        self.assertEqual(info.cli_version, "0.172.0")
        self.assertEqual(info.app_server_version, "0.172.0")
        self.assertEqual(info.managed_codex_version, "0.172.0")
        self.assertEqual(info.backend, "pid")
        self.assertTrue(info.managed_codex_path.endswith("codex.exe"))
        self.assertNotIn("/", info.managed_codex_path)

    def test_resolve_daemon_tui_command_uses_matching_managed_binary_on_drift(self):
        managed = os.path.join(self.temp.name, "packages", "app-server-daemon", "current", "bin", "codex.exe")
        os.makedirs(os.path.dirname(managed), exist_ok=True)
        with open(managed, "wb") as handle:
            handle.write(b"MZ")
        mixed_managed = managed.replace("\\packages\\", "\\packages/").replace("\\current\\", "/current\\")
        info = cdc.DaemonEndpointInfo(
            socket_path=self.socket_path,
            cli_version="0.172.0",
            app_server_version="0.173.0",
            managed_codex_path=mixed_managed,
            managed_codex_version="0.173.0",
        )
        resolved = cdc.resolve_daemon_tui_command(info, "codex.cmd", codex_home=self.temp.name)
        self.assertEqual(resolved, os.path.normpath(managed))

    def test_resolve_daemon_tui_command_keeps_configured_when_versions_match(self):
        info = cdc.DaemonEndpointInfo(
            socket_path=self.socket_path,
            cli_version="0.173.0",
            app_server_version="0.173.0",
        )
        self.assertEqual(
            cdc.resolve_daemon_tui_command(info, "codex.cmd", codex_home=self.temp.name),
            "codex.cmd",
        )

    def test_resolve_daemon_tui_command_fails_closed_for_unverified_managed_binary(self):
        inside = os.path.join(self.temp.name, "packages", "app-server-daemon", "current", "bin", "codex.exe")
        os.makedirs(os.path.dirname(inside), exist_ok=True)
        with open(inside, "wb") as handle:
            handle.write(b"MZ")
        outside_dir = tempfile.TemporaryDirectory()
        self.addCleanup(outside_dir.cleanup)
        outside = os.path.join(outside_dir.name, "codex.exe")
        with open(outside, "wb") as handle:
            handle.write(b"MZ")

        bad_cases = [
            cdc.DaemonEndpointInfo(self.socket_path, "0.172.0", "0.173.0", "", "", ""),
            cdc.DaemonEndpointInfo(self.socket_path, "0.172.0", "0.173.0", inside, "", "0.172.0"),
            cdc.DaemonEndpointInfo(self.socket_path, "0.172.0", "0.173.0", inside, "", ""),
            cdc.DaemonEndpointInfo(self.socket_path, "0.172.0", "0.173.0", outside, "", "0.173.0"),
            cdc.DaemonEndpointInfo(
                self.socket_path,
                "0.172.0",
                "0.173.0",
                os.path.join(self.temp.name, "packages", "missing", "codex.exe"),
                "",
                "0.173.0",
            ),
        ]
        for case in bad_cases:
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.resolve_daemon_tui_command(case, "codex.cmd", codex_home=self.temp.name)
            self.assertEqual(caught.exception.code, "version_incompatible")
            self.assertIn("0.172.0", caught.exception.detail)
            self.assertIn("0.173.0", caught.exception.detail)

        # Escaping codex_home via symlink/junction resolution is rejected even if lexical path is inside.
        escaped = cdc.DaemonEndpointInfo(self.socket_path, "0.172.0", "0.173.0", inside, "", "0.173.0")
        with patch.object(cdc.os.path, "realpath", side_effect=lambda p: outside if os.path.normcase(p) == os.path.normcase(inside) else p):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.resolve_daemon_tui_command(escaped, "codex.cmd", codex_home=self.temp.name)
            self.assertEqual(caught.exception.code, "version_incompatible")

    def test_inspect_fails_closed_when_not_running(self):
        completed = CompletedRun(stdout=daemon_version_json(self.socket_path, status="stopped"))
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_not_running")

    def test_inspect_rejects_unreadable_output(self):
        completed = CompletedRun(stdout="boom: not json", stderr="boom")
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_status_unreadable")

    def test_inspect_rejects_a_missing_socket_file(self):
        completed = CompletedRun(stdout=daemon_version_json(os.path.join(self.temp.name, "gone.sock")))
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_socket_missing")

    def test_ensure_starts_the_daemon_once_when_it_is_down(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if joined.endswith("version"):
                running = any(call.endswith("start") for call in calls)
                return CompletedRun(stdout=daemon_version_json(self.socket_path, status="running" if running else "stopped") + "\n")
            return CompletedRun(stdout="started\n")

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            info = cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        self.assertEqual(info.socket_path, self.socket_path)
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)
        self.assertTrue(calls[0].endswith("version"))

    def test_ensure_passes_a_longer_cold_start_budget_to_daemon_start(self):
        for requested, start_timeout in ((None, 15.0), (45.0, 45.0), (300.0, cdc.MAX_DAEMON_START_SEC)):
            timeouts = {}

            def fake_run(command, **kwargs):
                joined = " ".join(str(part) for part in command)
                timeouts.setdefault(joined.rsplit(" ", 1)[-1], []).append(kwargs["timeout"])
                if joined.endswith("version"):
                    running = "start" in timeouts
                    return CompletedRun(stdout=daemon_version_json(
                        self.socket_path, status="running" if running else "stopped") + "\n")
                return CompletedRun(stdout="started\n")

            kwargs = {} if requested is None else {"timeout_sec": requested}
            with self.subTest(requested=requested), patch.object(cdc.subprocess, "run", side_effect=fake_run):
                cdc.ensure_daemon_ready("codex.exe", **kwargs)
                self.assertEqual(len(timeouts["start"]), 1)
                self.assertAlmostEqual(timeouts["start"][0], start_timeout, delta=0.5)
                self.assertLessEqual(timeouts["start"][0], start_timeout)
                self.assertTrue(all(t <= 8.0 for t in timeouts["version"]))
        self.assertEqual(cdc.MAX_DAEMON_START_SEC, 45.0)

    def test_ensure_start_shares_the_deadline_and_still_probes_once(self):
        import time as real_time
        seen = {}

        def slow_first_probe(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            seen.setdefault("calls", []).append(joined)
            if joined.endswith("version") and len(seen["calls"]) == 1:
                real_time.sleep(0.3)
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(stdout=daemon_version_json(self.socket_path))

        def start(codex_exe, *, env=None, timeout_sec, codex_home=None):
            seen["start"] = timeout_sec

        with patch.object(cdc.subprocess, "run", side_effect=slow_first_probe), \
                patch.object(cdc, "_start_daemon", side_effect=start):
            cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        self.assertLessEqual(seen["start"], 0.75)

        # A start that ends after the deadline still gets one probe, and its success counts.
        probes = []

        def probe(command, **kwargs):
            probes.append(command)
            if len(probes) == 1:
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(stdout=daemon_version_json(self.socket_path))

        with patch.object(cdc.subprocess, "run", side_effect=probe), \
                patch.object(cdc, "_start_daemon", side_effect=lambda *a, **k: real_time.sleep(0.4)):
            info = cdc.ensure_daemon_ready("codex.exe", timeout_sec=0.3)
        self.assertEqual(info.socket_path, self.socket_path)
        self.assertEqual(len(probes), 2)

        # A probe that still finds nothing after the deadline reports the timeout with its cause.
        with patch.object(cdc.subprocess, "run",
                          return_value=CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)), \
                patch.object(cdc, "_start_daemon", side_effect=lambda *a, **k: real_time.sleep(0.4)):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready("codex.exe", timeout_sec=0.3)
        self.assertEqual(caught.exception.code, "daemon_start_timeout")
        self.assertIn("daemon_not_running", caught.exception.detail)

    def test_ensure_reuses_a_running_daemon(self):
        with patch.object(
            cdc.subprocess, "run", return_value=CompletedRun(stdout=daemon_version_json(self.socket_path))
        ) as run:
            cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        self.assertEqual(run.call_count, 1)

    def test_ensure_refuses_a_daemon_from_another_codex_home(self):
        with patch.object(
            cdc.subprocess, "run", return_value=CompletedRun(stdout=daemon_version_json(self.socket_path))
        ):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready("codex.exe", codex_home="C:\\Users\\alice\\.codex", timeout_sec=1.0)
        self.assertEqual(caught.exception.code, "codex_home_mismatch")

    def test_ensure_reports_a_version_mismatch(self):
        with patch.object(
            cdc.subprocess,
            "run",
            return_value=CompletedRun(stdout=daemon_version_json(self.socket_path, app_server="0.171.0")),
        ):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready(
                    "codex.exe", timeout_sec=1.0, expected_app_server_version="0.172.0"
                )
        self.assertEqual(caught.exception.code, "version_incompatible")

    def test_child_process_never_gets_a_window_on_windows(self):
        seen = {}

        def fake_run(command, **kwargs):
            seen.update(kwargs)
            return CompletedRun(stdout=daemon_version_json(self.socket_path))

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            cdc.inspect_daemon_status("codex.exe")
        self.assertIs(seen["stdin"], cdc.subprocess.DEVNULL)
        if os.name == "nt":
            self.assertEqual(seen["creationflags"], 0x08000000)

    def test_inspect_reads_a_windows_stale_socket_as_not_running(self):
        with patch.object(cdc.subprocess, "run",
                          return_value=CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_not_running")
        self.assertIn("os error 10061", caught.exception.detail)
        self.assertIn("daemon start", caught.exception.detail)
        self.assertNotIn("failed to connect to C:", caught.exception.detail)

    def test_inspect_reads_a_posix_refused_socket_as_not_running(self):
        with patch.object(cdc.subprocess, "run",
                          return_value=CompletedRun(returncode=1, stderr=REFUSED_CONTROL_SOCKET_STDERR)):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_not_running")
        self.assertIn("os error 111", caught.exception.detail)

    def test_inspect_reads_a_missing_socket_as_not_running(self):
        for stderr in (
            MISSING_CONTROL_SOCKET_STDERR,
            "Error: failed to connect to "
            "C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock\n\n"
            "Caused by:\n    The system cannot find the file specified. (os error 2)",
        ):
            with patch.object(cdc.subprocess, "run",
                              return_value=CompletedRun(returncode=1, stderr=stderr)):
                with self.assertRaises(cdc.CodexDaemonError) as caught:
                    cdc.inspect_daemon_status("codex.exe")
            self.assertEqual(caught.exception.code, "daemon_not_running")
            self.assertIn("socket file missing", caught.exception.detail)

    def test_inspect_reads_a_fresh_private_home_as_not_running(self):
        sock = "C:\\Users\\alice\\.hub-accounts\\0123\\app-server-control\\app-server-control.sock"
        for stderr, reason in (
            (f"Error: failed to connect to {sock}\n\nCaused by:\n"
             "    A socket operation encountered a dead network. (os error 10050)", "os error 10050"),
            (f"Error: failed to connect to {sock}\n\nCaused by:\n"
             "    The system cannot find the path specified. (os error 3)", "os error 3"),
        ):
            with patch.object(cdc.subprocess, "run",
                              return_value=CompletedRun(returncode=1, stderr=stderr)):
                with self.assertRaises(cdc.CodexDaemonError) as caught:
                    cdc.inspect_daemon_status("codex.exe")
            self.assertEqual(caught.exception.code, "daemon_not_running")
            self.assertIn(reason, caught.exception.detail)
            self.assertNotIn("hub-accounts", caught.exception.detail)

    def test_inspect_keeps_dead_network_without_connect_unreadable(self):
        for stderr in (
            "Error: A socket operation encountered a dead network. (os error 10050)",
            "Error: The system cannot find the path specified. (os error 3)",
            "Error: failed to connect to C:\\x\\app-server-control.sock: (os error 30)",
        ):
            with patch.object(cdc.subprocess, "run",
                              return_value=CompletedRun(returncode=1, stderr=stderr)):
                with self.assertRaises(cdc.CodexDaemonError) as caught:
                    cdc.inspect_daemon_status("codex.exe")
            self.assertEqual(caught.exception.code, "daemon_status_unreadable", stderr)

    def test_inspect_keeps_non_socket_failures_unreadable(self):
        cases = (
            CompletedRun(returncode=2, stderr="error: unrecognized subcommand 'daemon'"),
            CompletedRun(returncode=1, stderr=(
                "Error: failed to connect to "
                "C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock: "
                "Access is denied. (os error 5)"
            )),
            CompletedRun(returncode=1, stderr="connection refused"),
            CompletedRun(returncode=1, stderr=(
                "Error: failed to connect to "
                "C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock: "
                "An invalid argument was supplied. (os error 22)"
            )),
            CompletedRun(returncode=1, stderr="boom: not json"),
            CompletedRun(returncode=0, stdout="", stderr=""),
            CompletedRun(returncode=0, stdout="", stderr=STALE_CONTROL_SOCKET_STDERR),
        )
        for completed in cases:
            with patch.object(cdc.subprocess, "run", return_value=completed):
                with self.assertRaises(cdc.CodexDaemonError) as caught:
                    cdc.inspect_daemon_status("codex.exe")
            self.assertEqual(caught.exception.code, "daemon_status_unreadable", completed.stderr)

    def test_inspect_sanitizes_the_unreadable_detail(self):
        secret = "sk-live-0123456789abcdef"
        with patch.object(
            cdc.subprocess, "run",
            return_value=CompletedRun(returncode=1, stderr=f"Authorization: Bearer {secret} boom"),
        ):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_status_unreadable")
        self.assertNotIn(secret, caught.exception.detail)
        self.assertIn("<redacted>", caught.exception.detail)

    def test_ensure_starts_the_daemon_over_a_stale_socket(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if joined.endswith("version"):
                if any(call.endswith("start") for call in calls):
                    return CompletedRun(stdout=daemon_version_json(self.socket_path))
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(stdout="started\n")

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            info = cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        self.assertEqual(info.socket_path, self.socket_path)
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)
        self.assertTrue(calls[0].endswith("version"))

    def test_ensure_keeps_polling_while_the_new_daemon_binds(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if not joined.endswith("version"):
                return CompletedRun(stdout="started\n")
            versions = sum(1 for call in calls if call.endswith("version"))
            if versions == 1:
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            if versions == 2:
                # The stale file is still being replaced: a refusal here is not fatal.
                return CompletedRun(returncode=1, stderr=REFUSED_CONTROL_SOCKET_STDERR)
            return CompletedRun(stdout=daemon_version_json(self.socket_path))

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            info = cdc.ensure_daemon_ready("codex.exe", timeout_sec=2.0)
        self.assertEqual(info.socket_path, self.socket_path)
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)
        self.assertEqual(sum(1 for call in calls if call.endswith("version")), 3)

    def test_ensure_still_fails_closed_after_a_start(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if joined.endswith("version"):
                if any(call.endswith("start") for call in calls):
                    return CompletedRun(returncode=2, stderr="error: unrecognized subcommand 'daemon'")
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(stdout="started\n")

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        self.assertEqual(caught.exception.code, "daemon_status_unreadable")
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)

    def test_daemon_detail_is_sanitized_before_it_is_reported(self):
        reported = " ".join([
            "Authorization: Bearer abc123secretvalue",
            "token=9f8e7d0c1b2a",
            "api_key: sk-live-0123456789abcdef",
            "mcp_caller_token",
            "a" * 40,
            "line two",
        ])
        cleaned = cdc.sanitize_daemon_detail(reported)
        for secret in ("abc123secretvalue", "9f8e7d0c1b2a", "sk-live-0123456789abcdef", "a" * 40):
            self.assertNotIn(secret, cleaned)
        self.assertIn("<redacted>", cleaned)
        self.assertIn("line two", cleaned)
        self.assertLessEqual(len(cdc.sanitize_daemon_detail("x" * 500)), 200)

    def test_summarize_cli_error_joins_numbered_causes_and_skips_backtrace(self):
        summary = cdc._summarize_cli_error(
            "Error: failed to prepare the daemon\n\n"
            "Caused by:\n"
            "    0: outer cause\n"
            "    1: inner cause\n"
            "    1: inner cause\n\n"
            "Stack backtrace:\n"
            "   0: std::backtrace_rs::backtrace::libunwind::trace\n"
        )
        self.assertEqual(summary, "Error: failed to prepare the daemon | Caused by: outer cause | inner cause")
        clipped = cdc._summarize_cli_error(
            "Error: " + "x" * 300 + "\n\nCaused by:\n    root cause", limit=80
        )
        self.assertLessEqual(len(clipped), 80)
        self.assertTrue(clipped.endswith("| Caused by: root cause"))

    def test_start_failure_keeps_the_caused_by_chain_in_the_detail(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if joined.endswith("version"):
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(
                returncode=1,
                stderr=(
                    "Error: failed to bind the daemon control socket\n\n"
                    "Caused by:\n"
                    "    0: permission check refused the socket\n"
                    "    1: access is denied (os error 5)\n\n"
                    "Stack backtrace:\n"
                    "   0: std::backtrace_rs::backtrace::libunwind::trace\n"
                ),
            )

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready("codex.exe", timeout_sec=1.0)
        detail = caught.exception.detail
        self.assertEqual(caught.exception.code, "daemon_start_failed")
        self.assertIn("failed to bind the daemon control socket", detail)
        self.assertIn(
            "Caused by: permission check refused the socket | access is denied (os error 5)", detail
        )
        self.assertNotIn("std::backtrace_rs", detail)
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)

    def test_inspect_failure_paths_keep_the_caused_by_chain(self):
        unreadable = CompletedRun(
            returncode=1,
            stderr=(
                "Error: daemon version probe exploded\n\n"
                "Caused by:\n"
                "    schema cache is corrupt\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=unreadable):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_status_unreadable")
        self.assertIn("daemon version probe exploded", caught.exception.detail)
        self.assertIn("Caused by: schema cache is corrupt", caught.exception.detail)

        failed = CompletedRun(
            returncode=1,
            stdout=json.dumps({"status": "running", "cliVersion": "0.172.0"}),
            stderr=(
                "Error: malformed manifest\n\n"
                "Caused by:\n"
                "    unexpected end of JSON\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=failed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.inspect_daemon_status("codex.exe")
        self.assertEqual(caught.exception.code, "daemon_status_failed")
        self.assertIn("malformed manifest", caught.exception.detail)
        self.assertIn("Caused by: unexpected end of JSON", caught.exception.detail)

    def test_multiline_caused_by_chain_with_secrets_is_redacted(self):
        secret_token = "9f8e7d0c1b2a"
        secret_key = "sk-live-0123456789abcdef"
        completed = CompletedRun(
            returncode=1,
            stderr=(
                f"Error: daemon start rejected Authorization: Bearer {secret_token}\n\n"
                "Caused by:\n"
                f"    api_key: {secret_key}\n"
                "    upstream handshake was rejected\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc._start_daemon("codex.exe")
        detail = caught.exception.detail
        self.assertEqual(caught.exception.code, "daemon_start_failed")
        for secret in (secret_token, secret_key):
            self.assertNotIn(secret, detail)
        self.assertIn("<redacted>", detail)
        self.assertIn("Caused by: api_key=<redacted> | upstream handshake was rejected", detail)

    def test_start_reports_non_private_daemon_directory_with_repair_hint(self):
        calls = []

        def fake_run(command, **kwargs):
            joined = " ".join(str(part) for part in command)
            calls.append(joined)
            if joined.endswith("version"):
                return CompletedRun(returncode=1, stderr=STALE_CONTROL_SOCKET_STDERR)
            return CompletedRun(
                returncode=1,
                stderr=(
                    "Error: failed to create daemon state directory "
                    "E:\\Moved\\Users\\alice\\.codex\\app-server-daemon\n\n"
                    "Caused by:\n"
                    "    socket directory is not private to the current user\n"
                ),
            )

        with patch.object(cdc.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc.ensure_daemon_ready(
                    "codex.exe", codex_home="E:\\Moved\\Users\\alice\\.codex", timeout_sec=1.0
                )
        exc = caught.exception
        detail = exc.detail
        self.assertEqual(exc.code, "daemon_dir_not_private")
        self.assertIn("E:\\Moved\\Users\\alice\\.codex\\app-server-daemon", detail)
        self.assertIn("socket directory is not private to the current user", detail)
        self.assertIn("app-server-control", detail)
        if os.name == "nt":
            self.assertIn("icacls", detail)
            self.assertIn("/inheritance:r", detail)
            self.assertIn('/grant:r "%USERNAME%:(OI)(CI)F"', detail)
        else:
            self.assertIn("chmod 700", detail)
        self.assertLessEqual(len(detail), 400)
        # Fail-closed: a single start attempt, never retried as a transient daemon_not_running.
        self.assertEqual(sum(1 for call in calls if call.endswith("start")), 1)
        self.assertEqual(sum(1 for call in calls if call.endswith("version")), 1)

    def test_start_reports_untrusted_socket_directory_with_path_from_error(self):
        completed = CompletedRun(
            returncode=1,
            stderr=(
                "Error: failed to prepare the control socket\n\n"
                "Caused by:\n"
                "    untrusted socket directory: E:\\Moved\\alice\\.codex\\app-server-control\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc._start_daemon("codex.exe")
        exc = caught.exception
        self.assertEqual(exc.code, "daemon_dir_not_private")
        self.assertIn("untrusted socket directory", exc.detail)
        self.assertIn("E:\\Moved\\alice\\.codex\\app-server-control", exc.detail)
        self.assertIn("app-server-daemon and app-server-control", exc.detail)
        if os.name == "nt":
            self.assertIn("icacls", exc.detail)
        else:
            self.assertIn("chmod 700", exc.detail)

    def test_start_falls_back_to_known_codex_home_for_the_offending_directory(self):
        completed = CompletedRun(
            returncode=1,
            stderr=(
                "Error: failed to prepare the control socket\n\n"
                "Caused by:\n"
                "    untrusted socket directory\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc._start_daemon(
                    "codex.exe",
                    env={"CODEX_HOME": "C:\\Users\\alice\\.codex"},
                    codex_home="C:\\Users\\alice\\.codex",
                )
        exc = caught.exception
        self.assertEqual(exc.code, "daemon_dir_not_private")
        expected_dir = os.path.join("C:\\Users\\alice\\.codex", "app-server-daemon")
        self.assertIn(expected_dir, exc.detail)
        self.assertTrue("icacls" in exc.detail or "chmod 700" in exc.detail)

    def test_non_private_directory_detail_sanitizes_secrets_from_the_cause(self):
        secret = "sk-live-0123456789abcdef"
        completed = CompletedRun(
            returncode=1,
            stderr=(
                "Error: failed to create daemon state directory "
                "E:\\Moved\\.codex\\app-server-daemon\n\n"
                "Caused by:\n"
                f"    socket directory is not private to the current user api_key: {secret}\n"
            ),
        )
        with patch.object(cdc.subprocess, "run", return_value=completed):
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                cdc._start_daemon("codex.exe")
        exc = caught.exception
        self.assertEqual(exc.code, "daemon_dir_not_private")
        self.assertNotIn(secret, exc.detail)
        self.assertIn("<redacted>", exc.detail)
        self.assertIn("socket directory is not private to the current user", exc.detail)
        if os.name == "nt":
            self.assertIn("icacls", exc.detail)
        else:
            self.assertIn("chmod 700", exc.detail)

    def test_non_windows_repair_hint_uses_chmod_700(self):
        completed = CompletedRun(
            returncode=1,
            stderr=(
                "Error: failed to create daemon state directory "
                "/home/alice/.codex/app-server-daemon\n\n"
                "Caused by:\n"
                "    socket directory is not private to the current user\n"
            ),
        )
        with patch.object(cdc.os, "name", "posix"):
            with patch.object(cdc.subprocess, "run", return_value=completed):
                with self.assertRaises(cdc.CodexDaemonError) as caught:
                    cdc._start_daemon("codex.exe", codex_home="/home/alice/.codex")
        exc = caught.exception
        self.assertEqual(exc.code, "daemon_dir_not_private")
        self.assertIn("/home/alice/.codex/app-server-daemon", exc.detail)
        self.assertIn('chmod 700 "/home/alice/.codex/app-server-daemon"', exc.detail)
        self.assertNotIn("icacls", exc.detail)


# --------------------------------------------------------------------------------------------
# PID identities
# --------------------------------------------------------------------------------------------


class PidIdentityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.home = self.temp.name
        self.root = os.path.join(self.home, "app-server-daemon")
        os.makedirs(self.root)

    def write_pid(self, name, payload):
        path = os.path.join(self.root, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(payload if isinstance(payload, str) else json.dumps(payload))

    def test_reads_both_pid_files(self):
        self.write_pid("daemon.pid", {"pid": 65532, "processStartTime": "134404353639204337"})
        self.write_pid("daemon-updater.pid", {"pid": 65540, "processStartTime": "134404353639999999"})
        identities = cdc.read_daemon_pid_identities(self.home)
        self.assertEqual([item["role"] for item in identities], ["daemon", "daemon-updater"])
        self.assertEqual([item["pid"] for item in identities], [65532, 65540])
        self.assertEqual(identities[0]["process_start_time"], "134404353639204337")
        self.assertEqual(identities[0]["codex_home"], self.home)

    def test_missing_files_are_empty(self):
        self.assertEqual(cdc.read_daemon_pid_identities(self.home), [])

    def test_a_corrupt_file_is_skipped_and_the_other_still_read(self):
        self.write_pid("daemon.pid", "{not json")
        self.write_pid("daemon-updater.pid", {"pid": 1064, "processStartTime": "111"})
        identities = cdc.read_daemon_pid_identities(self.home)
        self.assertEqual([item["role"] for item in identities], ["daemon-updater"])
        self.assertEqual(identities[0]["pid"], 1064)

    def test_a_pid_file_without_a_pid_is_skipped(self):
        self.write_pid("daemon.pid", {"processStartTime": "1"})
        self.assertEqual(cdc.read_daemon_pid_identities(self.home), [])

    def test_protected_pids_require_a_matching_start_time(self):
        self.write_pid("daemon.pid", {"pid": 65532, "processStartTime": "134404353639204337"})
        self.write_pid("daemon-updater.pid", {"pid": 65540, "processStartTime": "999"})

        def probe(pid):
            return {65532: 134404353639204337, 65540: 123}.get(pid)

        self.assertEqual(cdc.daemon_protected_pids(self.home, start_time_probe=probe), {65532})

    def test_protected_pids_ignore_dead_processes(self):
        self.write_pid("daemon.pid", {"pid": 4242, "processStartTime": "5"})
        self.assertEqual(cdc.daemon_protected_pids(self.home, start_time_probe=lambda pid: None), set())


# --------------------------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------------------------


DEFAULT_HOME = "C:\\Users\\alice\\.codex"


class ClientTestCase(unittest.IsolatedAsyncioTestCase):
    """Shared wiring: a fake transport whose server knows the methods a session uses."""

    codex_home = DEFAULT_HOME

    def make_transport(self, handlers=None):
        return FakeDaemonTransport(handlers or {})

    def attach(self, transport, handlers=None, **client_kwargs):
        transport.handlers.update(handlers or {})
        transport.handlers.setdefault("initialize", lambda params: initialize_result(self.codex_home))
        client_kwargs.setdefault("codex_home", None)
        client = cdc.CodexDaemonClient(transport_factory=lambda path: transport, **client_kwargs)
        return client, transport

    async def settled(self, loops=6):
        for _ in range(loops):
            await asyncio.sleep(0.02)

    async def test_initialize_and_initialized_are_sent(self):
        transport = self.make_transport()
        client, _ = self.attach(transport)
        info = await client.connect("C:\\sock", timeout_sec=2.0)
        self.assertEqual(transport.sent[0]["method"], "initialize")
        self.assertEqual(transport.sent[0]["params"]["clientInfo"]["name"], "mcp-agent-hub")
        self.assertIs(transport.sent[0]["params"]["capabilities"]["experimentalApi"], True)
        initialized = transport.sent[1]
        self.assertEqual(initialized["method"], "initialized")
        self.assertNotIn("id", initialized)
        self.assertEqual(info["codex_home"], DEFAULT_HOME)
        self.assertTrue(client.connected)
        await client.close()

    async def test_codex_home_with_extended_prefix_matches(self):
        transport = self.make_transport()
        transport.handlers["initialize"] = lambda params: initialize_result("\\\\?\\C:\\Users\\alice\\.codex")
        client, _ = self.attach(transport)
        info = await client.connect("C:\\sock", expected_codex_home="c:\\users\\alice\\.codex", timeout_sec=2.0)
        self.assertEqual(info["codex_home"], DEFAULT_HOME)
        self.assertTrue(client.connected)
        await client.close()

    async def test_codex_home_mismatch_fails_closed(self):
        transport = self.make_transport()
        transport.handlers["initialize"] = lambda params: initialize_result("C:\\Other\\.codex")
        client, _ = self.attach(transport)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.connect("C:\\sock", expected_codex_home=DEFAULT_HOME, timeout_sec=2.0)
        self.assertEqual(caught.exception.code, "codex_home_mismatch")
        self.assertFalse(client.connected)
        self.assertTrue(transport.is_closed)

    async def test_missing_server_codex_home_also_fails_closed(self):
        transport = self.make_transport()
        transport.handlers["initialize"] = lambda params: ok({"userAgent": "codex/0.172.0"})
        client, _ = self.attach(transport)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.connect("C:\\sock", expected_codex_home=DEFAULT_HOME, timeout_sec=2.0)
        self.assertEqual(caught.exception.code, "codex_home_mismatch")

    async def test_config_read_skips_a_notification(self):
        notification = {
            "method": "remoteControl/status/changed",
            "params": {"enabled": True, "scope": "machine"},
        }
        config = {"mcp_servers": {"hub": {"url": "http://127.0.0.1:1/mcp", "enabled": True}}}

        transport = self.make_transport()
        transport.handlers["config/read"] = lambda params: [notification, ok({"config": config})]
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        result = await client.config_read("C:\\work", timeout_sec=2.0)
        self.assertEqual(result, config)
        self.assertEqual(transport.params_of("config/read"), {"cwd": "C:\\work"})
        await client.close()

    async def test_rpc_error_becomes_a_coded_error(self):
        transport = self.make_transport()
        transport.handlers["config/read"] = lambda params: error("no such cwd")
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.config_read("C:\\work")
        self.assertEqual(caught.exception.code, "rpc_error")
        self.assertIn("config/read", caught.exception.detail)
        await client.close()

    async def test_rpc_timeout_is_reported(self):
        transport = self.make_transport()
        transport.handlers["config/read"] = lambda params: None
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.config_read("C:\\work", timeout_sec=0.2)
        self.assertEqual(caught.exception.code, "rpc_timeout")
        await client.close()

    async def test_request_ids_are_monotonic(self):
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.config_read("C:\\a")
        await client.config_read("C:\\b")
        ids = [payload["id"] for payload in transport.sent if "id" in payload]
        self.assertEqual(ids, sorted(ids))
        self.assertEqual(len(set(ids)), len(ids))
        await client.close()

    # -- thread lifecycle ---------------------------------------------------------------

    async def test_thread_start_names_the_thread_to_flush_the_rollout(self):
        rollout = "\\\\?\\C:\\Users\\alice\\.codex\\sessions\\2026\\roll.jsonl"

        def start(params):
            return ok(
                {
                    "thread": {"id": "th-1", "path": rollout},
                    "model": "gpt-5",
                    "reasoningEffort": "high",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "user",
                    "sandbox": "workspace-write",
                    "cwd": "C:\\work",
                    "runtimeWorkspaceRoots": ["C:\\work"],
                }
            )

        transport = self.make_transport()
        client, _ = self.attach(
            transport, {"thread/start": start, "thread/name/set": lambda params: ok()}
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        summary = await client.thread_start(cwd="C:\\work", timeout_sec=2.0)
        self.assertEqual(summary["thread_id"], "th-1")
        self.assertEqual(summary["rollout_path"], rollout)
        self.assertEqual(summary["reasoning_effort"], "high")
        self.assertEqual(summary["runtime_workspace_roots"], ["C:\\work"])
        self.assertEqual(transport.rpc_methods, ["initialize", "thread/start", "thread/name/set"])
        self.assertEqual(transport.params_of("thread/name/set"), {"threadId": "th-1", "name": "th-1"})
        start_params = transport.params_of("thread/start")
        self.assertEqual(start_params["cwd"], "C:\\work")
        self.assertIs(start_params["ephemeral"], False)
        await client.close()

    async def test_thread_start_uses_the_given_title_and_passes_config(self):
        config = {"model_reasoning_effort": "high", "mcp_servers": {"hub": {"url": "http://127.0.0.1:1/mcp"}}}
        transport = self.make_transport()
        client, _ = self.attach(
            transport,
            {
                "thread/start": lambda params: ok({"thread": {"id": "th-2", "path": "C:\\r.jsonl"}}),
                "thread/name/set": lambda params: ok(),
            },
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.thread_start(cwd="C:\\work", title="Fix the flaky test", config=config, timeout_sec=2.0)
        self.assertEqual(transport.params_of("thread/name/set"), {"threadId": "th-2", "name": "Fix the flaky test"})
        start_params = transport.params_of("thread/start")
        self.assertEqual(start_params["config"], config)
        self.assertNotIn("model", start_params)
        await client.close()

    async def test_thread_start_survives_a_failed_rename(self):
        transport = self.make_transport()
        client, _ = self.attach(
            transport,
            {
                "thread/start": lambda params: ok({"thread": {"id": "th-3"}}),
                "thread/name/set": lambda params: error("name rejected"),
            },
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        with self.assertLogs("codex_daemon_client", level="WARNING") as logs:
            summary = await client.thread_start(cwd="C:\\work", timeout_sec=2.0)
        self.assertEqual(summary["thread_id"], "th-3")
        self.assertTrue(any("thread/name/set" in line for line in logs.output))
        await client.close()

        # The summary must not be a silent empty dict when the daemon returns no thread id either.

    async def test_thread_start_without_a_thread_id_is_an_error(self):
        transport = self.make_transport()
        client, _ = self.attach(transport, {"thread/start": lambda params: ok({})})
        await client.connect("C:\\sock", timeout_sec=2.0)
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.thread_start(cwd="C:\\work", timeout_sec=2.0)
        self.assertEqual(caught.exception.code, "thread_start_unconfirmed")
        await client.close()

    async def test_thread_resume_mounts_the_thread_with_config(self):
        config = {"mcp_servers": {"hub": {"url": "http://127.0.0.1:1/mcp", "http_headers": {"X-Agent-Hub-Caller-Token": "tok"}}}}
        transport = self.make_transport()
        client, _ = self.attach(
            transport,
            {
                "thread/resume": lambda params: ok(
                    {"thread": {"id": "th-1", "path": "C:\\r.jsonl"}, "model": "gpt-5", "cwd": "C:\\work"}
                )
            },
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        summary = await client.thread_resume("th-1", cwd="C:\\work", config=config, timeout_sec=2.0)
        self.assertEqual(summary["thread_id"], "th-1")
        self.assertEqual(summary["model"], "gpt-5")
        resume_params = transport.params_of("thread/resume")
        self.assertEqual(resume_params["threadId"], "th-1")
        self.assertEqual(resume_params["config"], config)
        await client.close()

    async def test_start_and_resume_omit_nulls_at_the_rpc_boundary(self):
        transport = self.make_transport()
        client, _ = self.attach(transport, {
            "thread/start": lambda params: ok({"thread": {"id": "th-1"}}),
            "thread/resume": lambda params: ok({"thread": {"id": "th-1"}}),
            "thread/name/set": lambda params: ok(),
        })
        await client.connect("C:\\sock", timeout_sec=2.0)
        config = {
            "model_reasoning_effort": None,
            "mcp_servers": {"hub": {"tool_timeout_sec": None, "enabled": False}},
            "other": {"items": [None, {"missing": None, "zero": 0}, ""]},
        }
        expected = {
            "mcp_servers": {"hub": {"enabled": False}},
            "other": {"items": [{"zero": 0}, ""]},
        }
        await client.thread_start(cwd="C:\\work", config=config, timeout_sec=2.0)
        await client.thread_resume("th-1", config=config, timeout_sec=2.0)
        for method in ("thread/start", "thread/resume"):
            self.assertEqual(transport.params_of(method)["config"], expected)
        self.assertIsNone(config["mcp_servers"]["hub"]["tool_timeout_sec"])
        await client.close()

    async def test_thread_unsubscribe_never_archives(self):
        transport = self.make_transport()
        client, _ = self.attach(transport, {"thread/unsubscribe": lambda params: ok()})
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.thread_unsubscribe("th-1", timeout_sec=2.0)
        self.assertEqual(transport.rpc_methods, ["initialize", "thread/unsubscribe"])
        self.assertEqual(transport.params_of("thread/unsubscribe"), {"threadId": "th-1"})
        self.assertNotIn("thread/archive", transport.rpc_methods)
        await client.close()

    async def test_thread_read_never_asks_for_turns(self):
        transport = self.make_transport()
        client, _ = self.attach(
            transport,
            {"thread/read": lambda params: ok({"thread": {"id": "th-1", "status": {"type": "idle"}}})},
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        read = await client.thread_read("th-1", timeout_sec=2.0)
        self.assertEqual(read["status"], {"type": "idle"})
        self.assertEqual(transport.params_of("thread/read"), {"threadId": "th-1", "includeTurns": False})
        await client.close()

    # -- notifications ------------------------------------------------------------------

    async def test_notifications_update_thread_state(self):
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1", "status": "inProgress"}}})
        await self.settled()
        state = client.get_thread_state("th-1")
        self.assertEqual(state["active_turn_id"], "t-1")
        self.assertEqual(state["turn_seq"], 1)

        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-1", "status": "completed"}}})
        await self.settled()
        state = client.get_thread_state("th-1")
        self.assertIsNone(state["active_turn_id"])
        self.assertEqual(state["last_completed_turn_id"], "t-1")
        self.assertEqual(state["last_completed_status"], "completed")
        self.assertEqual(state["turn_seq"], 2)
        self.assertEqual(state["thread_status"], None)

        transport.push({"method": "thread/status/changed", "params": {"threadId": "th-1", "status": {"type": "idle"}}})
        await self.settled()
        self.assertEqual(client.get_thread_state("th-1")["thread_status"], {"type": "idle"})
        await client.close()

    async def test_an_older_turn_completion_does_not_clear_the_active_turn(self):
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-2"}}})
        await self.settled()
        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        self.assertEqual(client.get_thread_state("th-1")["active_turn_id"], "t-2")
        await client.close()

    async def test_subscribers_receive_thread_notifications(self):
        events = []
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        client.subscribe_thread_events("th-1", lambda thread_id, method, params: events.append((thread_id, method)))
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        transport.push({"method": "turn/completed", "params": {"threadId": "th-2", "turn": {"id": "t-9"}}})
        await self.settled()
        self.assertEqual(events, [("th-1", "turn/started")])
        client.unsubscribe_thread_events("th-1")
        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        self.assertEqual(len(events), 1)
        await client.close()

    async def test_a_raising_subscriber_does_not_break_the_reader(self):
        def boom(*args):
            raise RuntimeError("subscriber bug")

        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        client.subscribe_thread_events("th-1", boom)
        with self.assertLogs("codex_daemon_client", level="WARNING"):
            transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
            await self.settled()
        client.unsubscribe_thread_events("th-1")
        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        self.assertEqual(client.get_thread_state("th-1")["active_turn_id"], None)
        await client.close()

    async def test_get_thread_state_for_an_unknown_thread(self):
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        state = client.get_thread_state("never-seen")
        self.assertEqual(
            state,
            {
                "thread_id": "never-seen",
                "active_turn_id": None,
                "last_completed_turn_id": None,
                "last_completed_status": None,
                "thread_status": None,
                "turn_seq": 0,
            },
        )
        await client.close()

    # -- interrupt_turn -----------------------------------------------------------------

    def interrupt_client(self, handlers):
        transport = self.make_transport()
        client, _ = self.attach(transport, handlers)
        return client, transport

    async def test_interrupt_of_an_idle_thread_is_not_needed(self):
        client, transport = self.interrupt_client(
            {"thread/read": lambda params: ok({"thread": {"status": {"type": "idle"}}})}
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        result = await client.interrupt_turn("th-1", timeout_sec=1.0)
        self.assertEqual(result["state"], "not_needed")
        self.assertEqual(result["evidence"], "thread_idle")
        self.assertIsNone(result["turn_id"])
        self.assertNotIn("turn/interrupt", transport.rpc_methods)
        await client.close()

    async def test_interrupt_of_an_unloaded_thread_is_not_needed(self):
        client, transport = self.interrupt_client(
            {"thread/read": lambda params: ok({"thread": {"status": {"type": "notLoaded"}}})}
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        result = await client.interrupt_turn("th-1", timeout_sec=1.0)
        self.assertEqual(result["state"], "not_needed")
        self.assertNotIn("turn/interrupt", transport.rpc_methods)
        await client.close()

    async def test_a_thread_without_a_status_is_never_called_idle(self):
        client, transport = self.interrupt_client(
            {"thread/read": lambda params: ok({"thread": {"id": "th-1"}})}
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        result = await client.interrupt_turn("th-1", timeout_sec=1.0)
        self.assertEqual(result["state"], "unconfirmed")
        self.assertEqual(result["evidence"], "missing_thread_status")
        self.assertNotEqual(result["state"], "not_needed")
        self.assertNotIn("turn/interrupt", transport.rpc_methods)
        await client.close()

    async def test_an_old_turn_completion_is_ignored_and_the_target_one_stops_it(self):
        state = {"type": "active"}
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": state["type"]}}}),
                "turn/interrupt": lambda params: ok({}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-2"}}})
        await self.settled()
        task = asyncio.create_task(
            client.interrupt_turn("th-1", timeout_sec=3.0, poll_interval_sec=0.05)
        )
        await self.settled()
        self.assertIn("turn/interrupt", transport.rpc_methods)
        self.assertEqual(transport.params_of("turn/interrupt"), {"threadId": "th-1", "turnId": "t-2"})

        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-1", "status": "completed"}}})
        await self.settled()
        self.assertFalse(task.done(), "an older turn finishing must not count as stopped")

        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-2", "status": "interrupted"}}})
        result = await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["turn_id"], "t-2")
        self.assertEqual(result["evidence"], "turn_completed:interrupted")
        self.assertGreaterEqual(result["elapsed_ms"], 0)
        await client.close()

    async def test_only_an_ack_without_a_terminal_state_times_out(self):
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": "active"}}}),
                "turn/interrupt": lambda params: ok({}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        result = await client.interrupt_turn("th-1", timeout_sec=0.5, poll_interval_sec=0.1)
        self.assertEqual(result["state"], "timeout")
        self.assertEqual(result["evidence"], "turn_not_terminal")
        self.assertNotEqual(result["state"], "stopped")
        await client.close()

    async def test_losing_the_connection_while_waiting_reports_disconnected(self):
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": "active"}}}),
                "turn/interrupt": lambda params: ok({}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        task = asyncio.create_task(
            client.interrupt_turn("th-1", timeout_sec=3.0, poll_interval_sec=0.05)
        )
        await self.settled()
        with self.assertLogs("codex_daemon_client", level="WARNING") as logs:
            transport.close()
            result = await asyncio.wait_for(task, timeout=2.0)
        self.assertTrue(any("lost" in line for line in logs.output))
        self.assertEqual(result["state"], "disconnected")
        self.assertEqual(result["evidence"], "connection_lost")
        await client.close()

    async def test_no_turn_id_falls_back_to_the_turns_list(self):
        state = {"type": "active"}
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": state["type"]}}}),
                "thread/turns/list": lambda params: ok(
                    {"turns": [{"id": "t-9", "status": {"type": "inProgress"}}, {"id": "t-8", "status": {"type": "completed"}}]}
                ),
                "turn/interrupt": lambda params: ok({}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        task = asyncio.create_task(
            client.interrupt_turn("th-1", timeout_sec=3.0, poll_interval_sec=0.05)
        )
        await self.settled()
        self.assertEqual(transport.params_of("turn/interrupt"), {"threadId": "th-1", "turnId": "t-9"})
        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-9", "status": "interrupted"}}})
        result = await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["turn_id"], "t-9")
        await client.close()

    async def test_no_turn_id_and_an_empty_turns_list_is_unconfirmed(self):
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": "active"}}}),
                "thread/turns/list": lambda params: ok({"turns": []}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        result = await client.interrupt_turn("th-1", timeout_sec=1.0)
        self.assertEqual(result["state"], "unconfirmed")
        self.assertEqual(result["evidence"], "missing_turn_id")
        self.assertIsNone(result["turn_id"])
        self.assertNotIn("turn/interrupt", transport.rpc_methods)
        await client.close()

    async def test_a_thread_going_idle_confirms_the_stop_without_a_completion(self):
        state = {"type": "active"}
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": state["type"]}}}),
                "turn/interrupt": lambda params: ok({}),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        task = asyncio.create_task(
            client.interrupt_turn("th-1", timeout_sec=3.0, poll_interval_sec=0.1)
        )
        await self.settled()
        state["type"] = "idle"
        result = await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(result["state"], "stopped")
        self.assertEqual(result["evidence"], "thread_idle")
        await client.close()

    async def test_an_interrupt_rpc_error_is_reported_as_an_error(self):
        client, transport = self.interrupt_client(
            {
                "thread/read": lambda params: ok({"thread": {"status": {"type": "active"}}}),
                "turn/interrupt": lambda params: error("turn not found"),
            }
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        transport.push({"method": "turn/started", "params": {"threadId": "th-1", "turn": {"id": "t-1"}}})
        await self.settled()
        result = await client.interrupt_turn("th-1", timeout_sec=0.5, poll_interval_sec=0.1)
        self.assertEqual(result["state"], "error")
        self.assertEqual(result["evidence"], "interrupt_rpc_error")
        self.assertEqual(result["turn_id"], "t-1")
        await client.close()

    async def test_an_explicit_turn_id_skips_the_read(self):
        results = []

        def interrupt(params):
            results.append(params["turnId"])
            return ok({})

        client, transport = self.interrupt_client({"turn/interrupt": interrupt})
        await client.connect("C:\\sock", timeout_sec=2.0)
        task = asyncio.create_task(
            client.interrupt_turn("th-1", turn_id="t-5", timeout_sec=3.0, poll_interval_sec=0.05)
        )
        await self.settled()
        self.assertEqual(results, ["t-5"])
        rpc = transport.rpc_methods
        self.assertLess(rpc.index("turn/interrupt"), rpc.index("thread/read"))
        transport.push({"method": "turn/completed", "params": {"threadId": "th-1", "turn": {"id": "t-5", "status": "interrupted"}}})
        result = await asyncio.wait_for(task, timeout=2.0)
        self.assertEqual(result["state"], "stopped")
        await client.close()

    # -- secrets ------------------------------------------------------------------------

    async def test_a_header_token_never_reaches_an_error_message_or_a_log(self):
        token = "hub-caller-token-6f1c2d3e"
        config = {
            "mcp_servers": {
                "hub": {
                    "url": "http://127.0.0.1:8899/mcp",
                    "http_headers": {"X-Agent-Hub-Caller-Token": token},
                    "env_http_headers": {"Authorization": token},
                }
            }
        }
        transport = self.make_transport()
        client, _ = self.attach(
            transport, {"thread/start": lambda params: error(f"bad config for header {token}")}
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        records = capture_module_logs()
        try:
            with self.assertRaises(cdc.CodexDaemonError) as caught:
                await client.thread_start(cwd="C:\\work", config=config, timeout_sec=2.0)
        finally:
            records.stop()
        self.assertNotIn(token, str(caught.exception))
        self.assertNotIn(token, json.dumps(caught.exception.as_dict()))
        self.assertNotIn(token, records.text())
        self.assertIn("<redacted>", str(caught.exception))
        await client.close()

    async def test_the_redaction_also_covers_a_nested_header_mapping(self):
        token = "another-secret-token-9931"
        transport = self.make_transport()
        client, _ = self.attach(transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.config_read("C:\\work")
        client._secrets.update(cdc.collect_secrets({"http_headers": {"X-Agent-Hub-Caller-Token": token}}, set()))
        self.assertNotIn(token, client._redact(f"see {token} here"))
        self.assertEqual(client._redact(f"see {token} here"), "see <redacted> here")
        await client.close()


class ClientWiringTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_socket_path_alone_is_enough_when_a_transport_is_injected(self):
        transport = FakeDaemonTransport({"initialize": lambda params: initialize_result(DEFAULT_HOME)})
        client = cdc.CodexDaemonClient(
            transport_factory=lambda path: transport,
            endpoint_resolver=lambda: self.fail("the resolver must not run when a path is given"),
        )
        await client.connect("C:\\sock", timeout_sec=2.0)
        self.assertEqual(client.socket_path, "C:\\sock")
        await client.close()

    async def test_an_endpoint_resolver_supplies_the_socket_path(self):
        transport = FakeDaemonTransport({"initialize": lambda params: initialize_result(DEFAULT_HOME)})
        resolved = cdc.DaemonEndpointInfo(socket_path="\\\\?\\C:\\Users\\alice\\.codex\\app-server-control\\app-server-control.sock")
        client = cdc.CodexDaemonClient(
            transport_factory=lambda path: transport,
            endpoint_resolver=lambda: resolved,
        )
        info = await client.connect(timeout_sec=2.0)
        self.assertEqual(info["socket_path"], cdc.strip_extended_path_prefix(resolved.socket_path))
        await client.close()

    async def test_close_is_idempotent(self):
        transport = FakeDaemonTransport({"initialize": lambda params: initialize_result(DEFAULT_HOME)})
        client = cdc.CodexDaemonClient(transport_factory=lambda path: transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.close()
        await client.close()
        self.assertFalse(client.connected)
        self.assertTrue(transport.is_closed)

    async def test_calls_after_close_fail_closed(self):
        transport = FakeDaemonTransport({"initialize": lambda params: initialize_result(DEFAULT_HOME)})
        client = cdc.CodexDaemonClient(transport_factory=lambda path: transport)
        await client.connect("C:\\sock", timeout_sec=2.0)
        await client.close()
        with self.assertRaises(cdc.CodexDaemonError) as caught:
            await client.config_read("C:\\work")
        self.assertEqual(caught.exception.code, "not_connected")


if __name__ == "__main__":
    unittest.main()
