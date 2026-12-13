from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from routing_critic_config import RoutingCriticConfig
from routing_critic_secrets import RoutingCriticSecretStore, SecretStorageUnsupported, TEMP_PREFIX
from approval_review_policy import check_request


class RoutingCriticSecretTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = RoutingCriticSecretStore(temporary.name)
        self.config = RoutingCriticConfig(base_url="https://example.invalid/v1", api_key_env="TEST_CRITIC_KEY")
        self.key = "fake-key-long-a1b2"

    @unittest.skipUnless(os.name == "nt", "requires Windows DPAPI")
    def test_dpapi_binding_priority_and_redaction(self):
        self.store.save_key("HTTPS://EXAMPLE.invalid:443/v1/", self.key)
        document = self.store.path.read_text(encoding="utf-8")
        self.assertNotIn(self.key, document)
        self.assertEqual(json.loads(document)["bound_base_url"], self.config.base_url)
        with patch.dict(os.environ, {"TEST_CRITIC_KEY": ""}):
            key, state = self.store.resolve_key(self.config)
            self.assertEqual((key, state["active_key_source"], state["saved_key_hint"]),
                             (self.key, "saved", "...a1b2"))
            other = replace(self.config, base_url="https://other.invalid/v1")
            key, state = self.store.resolve_key(other)
            self.assertEqual((key, state["active_key_source"]), ("", "none"))
            self.assertTrue(state["saved_key_endpoint_mismatch"])
            outer = json.loads(document)
            outer["bound_base_url"] = other.base_url
            self.store.path.write_text(json.dumps(outer), encoding="utf-8")
            self.assertTrue(self.store.status(other)["saved_key_endpoint_mismatch"])

        with patch.dict(os.environ, {"TEST_CRITIC_KEY": "fixture-env-key"}):
            key, state = self.store.resolve_key(self.config)
            self.assertEqual((key, state["active_key_source"]), ("fixture-env-key", "env"))
            self.assertEqual(self.store.saved_key_value(), self.key)
        with patch.dict(os.environ, {"TEST_CRITIC_KEY": "invalid\n"}):
            self.assertEqual(self.store.resolve_key(self.config)[0], "")

        self.store.save_key(self.config.base_url, "short")
        self.assertEqual(self.store.status(self.config)["saved_key_hint"], "saved")

    def test_invalid_env_disables_even_a_readable_saved_key(self):
        base = self.config.base_url
        with patch.object(self.store, "_read", return_value=((self.key, base, base), False)), \
                patch.dict(os.environ, {"TEST_CRITIC_KEY": "broken\x7fkey"}):
            key, status = self.store.resolve_key(self.config)
        self.assertEqual(key, "")
        self.assertTrue(status["env_key_invalid"])
        self.assertTrue(status["has_saved_key"])
        self.assertFalse(status["env_key_set"])
        self.assertEqual(status["active_key_source"], "none")

    def test_atomic_replace_retries_transient_locks_and_cleans_up_on_exhaustion(self):
        sharing = OSError("sharing violation")
        sharing.winerror = 32
        original = os.replace
        failures = [PermissionError("locked"), sharing]

        def replace_after_unlock(source, target):
            if failures:
                raise failures.pop()
            original(source, target)

        with patch("routing_critic_secrets.time.sleep") as sleep, \
                patch("routing_critic_secrets.os.replace", side_effect=replace_after_unlock):
            self.store._atomic_write(b"first")
            self.assertEqual(sleep.call_count, 2)
            sleep.assert_called_with(0.03)
        with patch("routing_critic_secrets.time.sleep") as sleep, \
                patch("routing_critic_secrets.os.replace", side_effect=sharing) as replace_file:
            with self.assertRaises(OSError):
                self.store._atomic_write(b"second")
            self.assertEqual(replace_file.call_count, 10)
            self.assertEqual(sleep.call_count, 9)
        self.assertEqual(self.store.snapshot(), b"first")
        self.assertEqual(list(self.store.data_dir.glob(TEMP_PREFIX + "*")), [])

    def test_canonical_binding(self):
        from routing_critic_config import canonical_base_url
        self.assertEqual(canonical_base_url("http://[::1]:80/Path///"), "http://[::1]/Path")
        for bad in ("http://remote", "https://h:0", "https://u@h", "https://h?", "ftp://h", None):
            self.assertEqual(canonical_base_url(bad), "")

    def test_unsupported_storage_and_corrupt_ciphertext(self):
        with patch("routing_critic_secrets.storage_supported", return_value=False):
            with self.assertRaisesRegex(SecretStorageUnsupported, "api_key_env"):
                self.store.save_key(self.config.base_url, self.key)
        self.assertFalse(self.store.path.exists())
        self.store.path.write_text('{"version":1,"ciphertext":"ZmFrZQ=="}', encoding="utf-8")
        with patch.dict(os.environ, {"TEST_CRITIC_KEY": ""}):
            key, status = self.store.resolve_key(self.config)
        self.assertEqual(key, "")
        self.assertTrue(status["has_saved_key"])
        self.assertTrue(status["saved_key_unreadable"])

    def test_failed_atomic_replace_preserves_existing_file_and_removes_temp(self):
        self.store.path.write_bytes(b"old encrypted bytes")
        with patch("routing_critic_secrets.storage_supported", return_value=True), \
                patch("routing_critic_secrets._dpapi", return_value=b"new encrypted bytes"), \
                patch("routing_critic_secrets.os.replace", side_effect=OSError("fixture")) as replace_file:
            with self.assertRaises(OSError):
                self.store.save_key(self.config.base_url, self.key)
        source, destination = map(Path, replace_file.call_args.args)
        self.assertEqual((source.parent, destination), (self.store.path.parent, self.store.path))
        self.assertTrue(source.name.startswith(TEMP_PREFIX))
        self.assertEqual(self.store.path.read_bytes(), b"old encrypted bytes")
        self.assertEqual(list(source.parent.glob(TEMP_PREFIX + "*")), [])

    def test_worker_path_gate_protects_secret_and_temp_files(self):
        for operand in (self.store.path.name, TEMP_PREFIX + "fixture", "nested/" + self.store.path.name):
            with self.subTest(operand=operand):
                command = "cat " + operand
                request = {"kind": "approval_request", "options": ["Approve", "Deny"], "metadata": {
                    "command": command, "command_source": "transcript", "command_truncated": False,
                    "omp_prompt": "tool", "call_id": "fixture", "screen_matched": True,
                    "transcript_tool": "bash", "option_actions": ["approve_once", "deny"],
                }}
                gate = check_request("omp", request, self.store.data_dir, [], [], lambda _: False)
                self.assertEqual(gate.reason, "protected_path")
