import json
import os
import unittest
from unittest.mock import patch

import httpx

from approval_reviewer_backend import BackendError, BackendTimeout, ReviewerBackend
from approval_reviewer_config import BackendConfig


class BackendTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_honors_proxy_setting_without_following_redirects(self):
        async_client = httpx.AsyncClient
        key = {"TEST_KEY": "local-secret"}
        for use_env_proxy in (True, False):
            calls = []

            def redirect(request):
                calls.append(request.url.host)
                return httpx.Response(302, headers={"location": "https://redirect.invalid/v1"})

            cfg = BackendConfig(base_url="https://test.invalid", model="review", api_key_env="TEST_KEY",
                                use_env_proxy=use_env_proxy)
            with self.subTest(use_env_proxy=use_env_proxy), patch.dict(os.environ, key), patch(
                "approval_reviewer_backend.httpx.AsyncClient", wraps=async_client
            ) as client, self.assertRaises(BackendError):
                await ReviewerBackend(httpx.MockTransport(redirect)).review(cfg, "{}", 1)
            self.assertIs(client.call_args.kwargs["trust_env"], use_env_proxy)
            self.assertIs(client.call_args.kwargs["follow_redirects"], False)
            self.assertEqual(calls, ["test.invalid"])

    async def test_protocols_are_zero_tool_and_use_environment_credentials(self):
        payload = '{"nonce":"one"}'
        for protocol, suffix, response in (
            ("chat_completions", "/chat/completions",
             {"choices": [{"message": {"content": "verdict"}}]}),
            ("responses", "/responses", {"output_text": "verdict"}),
            ("responses", "/responses", {"output": [{"type": "reasoning"}, {"type": "message", "content": [
                {"type": "output_text", "text": "ver"}, {"type": "output_text", "text": "dict"}]}]}),
        ):
            for url in ("https://test.invalid/v1", "https://test.invalid/v1" + suffix):
                def handle(req):
                    self.assertEqual(req.url.path, "/v1" + suffix)
                    self.assertEqual(req.headers["authorization"], "Bearer local-secret")
                    self.assertEqual(req.headers["x-tenant"], "test-tenant")
                    body = json.loads(req.content)
                    self.assertFalse({"tool_choice", "tools", "functions"} & body.keys())
                    self.assertNotIn("local-secret", req.content.decode())
                    if protocol == "responses":
                        self.assertEqual(body["input"][1]["content"], payload)
                        self.assertEqual(body["text"]["format"]["type"], "json_object")
                    else:
                        self.assertEqual(body["messages"][1]["content"], payload)
                        self.assertEqual(body["response_format"]["type"], "json_object")
                    return httpx.Response(200, json=response)
                with self.subTest(protocol=protocol, url=url), patch.dict(
                    os.environ, {"TEST_KEY": "local-secret", "TEST_TENANT": "test-tenant"}
                ):
                    backend = ReviewerBackend(httpx.MockTransport(handle))
                    config = BackendConfig(protocol, url, "review-model", "TEST_KEY",
                                           {"X-Tenant": {"env": "TEST_TENANT"}})
                    self.assertEqual(await backend.review(config, payload, 1), "verdict")

    async def test_errors_redact_upstream(self):
        def timeout(req):
            raise httpx.ReadTimeout("local-secret", request=req)

        for transport, failure in ((timeout, BackendTimeout),
                                   (lambda _: httpx.Response(403, text="local-secret"), BackendError),
                                   (lambda _: httpx.Response(200, json={"choices": []}), BackendError)):
            with patch.dict(os.environ, {"TEST_KEY": "local-secret"}), self.assertRaises(failure) as ctx:
                await ReviewerBackend(httpx.MockTransport(transport)).review(
                    BackendConfig(base_url="https://test.invalid", model="review", api_key_env="TEST_KEY"), "{}", 1
                )
            self.assertNotIn("local-secret", str(ctx.exception))
