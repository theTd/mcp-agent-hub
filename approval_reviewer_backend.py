"""Zero-tool model transport. Errors crossing this boundary carry no upstream data."""
import json
import os

import httpx

from approval_review_payload import SYSTEM_PROMPT


class BackendError(RuntimeError):
    pass


class BackendTimeout(BackendError):
    pass


def extract_text(protocol, data):
    if protocol == "chat_completions":
        return data["choices"][0]["message"]["content"]
    if data.get("status") not in (None, "completed"):
        raise ValueError("Incomplete response")
    if isinstance(data.get("output_text"), str) and data["output_text"]:
        return data["output_text"]
    return "".join(
        part["text"]
        for item in data["output"] if item.get("type") in (None, "message")
        for part in item.get("content", []) if part.get("type") in (None, "output_text")
    )


class ReviewerBackend:
    def __init__(self, transport=None):
        self.transport = transport

    @staticmethod
    def redact(cfg, text):
        env_names = [cfg.api_key_env, *(value["env"] for value in cfg.extra_headers.values()
                                       if isinstance(value, dict))]
        keys = (os.environ.get(name, "") for name in env_names)
        static = (value for value in cfg.extra_headers.values() if isinstance(value, str))
        for secret in sorted({value for value in (*keys, *static) if value}, key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        return text[:300]

    async def review(self, cfg, payload, timeout):
        try:
            headers = {name: os.environ[value["env"]] if isinstance(value, dict) else value
                       for name, value in cfg.extra_headers.items()}
            key = os.environ[cfg.api_key_env]
            if not key:
                raise ValueError("Empty credential")
            headers["Authorization"] = f"Bearer {key}"
            body = {"model": cfg.model}
            fmt = {"type": "json_object"}
            messages = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": payload}]
            if cfg.protocol == "responses":
                body.update(input=messages, text={"format": fmt})
                if cfg.reasoning_effort:
                    body["reasoning"] = {"effort": cfg.reasoning_effort}
            else:
                body.update(messages=messages, response_format=fmt)
                if cfg.reasoning_effort:
                    body["reasoning_effort"] = cfg.reasoning_effort
            async with httpx.AsyncClient(transport=self.transport, timeout=timeout,
                                         follow_redirects=False, trust_env=cfg.use_env_proxy) as client:
                async with client.stream("POST", cfg.endpoint, json=body, headers=headers) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        raw.extend(chunk)
                        if len(raw) > 512 * 1024:
                            raise ValueError("Approval reviewer response exceeded the allowed size")
                return extract_text(cfg.protocol, json.loads(raw))
        except httpx.TimeoutException:
            raise BackendTimeout("Approval reviewer upstream timed out") from None
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise BackendError("Approval reviewer upstream failed") from None
