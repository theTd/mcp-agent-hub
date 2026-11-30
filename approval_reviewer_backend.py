"""Zero-tool model transport. Errors crossing this boundary carry no upstream data."""
import json
import os

import httpx

from approval_review_payload import SYSTEM_PROMPT


class BackendError(RuntimeError):
    pass


class BackendTimeout(BackendError):
    pass


class BackendAuthError(BackendError):
    pass


class BackendConnectionError(BackendError):
    pass


class MissingCredential(BackendError):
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


def _header_values(cfg):
    values = []
    for value in cfg.extra_headers.values():
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, dict) and isinstance(value.get("env"), str):
            values.append(os.environ.get(value["env"], ""))
    return [value for value in values if value]


def redact_text(cfg, text, secrets=None):
    """Remove every credential this process could send for `cfg` from an upstream sentence."""
    values = set(_header_values(cfg))
    env_key = os.environ.get(cfg.api_key_env, "")
    if env_key:
        values.add(env_key)
    if secrets is not None:
        saved = secrets.saved_key_value()
        if saved:
            values.add(saved)
    for secret in sorted(values, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text[:300]


class ReviewerBackend:
    def __init__(self, transport=None, secrets=None):
        self.transport = transport
        self.secrets = secrets

    def credential(self, cfg):
        if self.secrets is not None:
            return self.secrets.resolve_key(cfg)
        key = os.environ.get(cfg.api_key_env, "")
        return key, {"active_key_source": "env" if key else "none"}

    def redact(self, cfg, text):
        return redact_text(cfg, text, self.secrets)

    def _headers(self, cfg, key):
        headers = {name: os.environ[value["env"]] if isinstance(value, dict) else value
                   for name, value in cfg.extra_headers.items()}
        headers["Authorization"] = f"Bearer {key}"
        return headers

    def _client(self, cfg, timeout):
        return httpx.AsyncClient(transport=self.transport, timeout=timeout,
                                 follow_redirects=False, trust_env=cfg.use_env_proxy)

    async def review(self, cfg, payload, timeout):
        try:
            key, _ = self.credential(cfg)
            if not key:
                raise MissingCredential("Empty credential")
            headers = self._headers(cfg, key)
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
            async with self._client(cfg, timeout) as client:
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
        except MissingCredential:
            raise
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise BackendError("Approval reviewer upstream failed") from None

    async def probe(self, cfg, timeout):
        """One minimal, zero-tool request with the saved configuration; no retries, no redirects."""
        try:
            key, _ = self.credential(cfg)
            if not key:
                raise MissingCredential("Empty credential")
            headers = self._headers(cfg, key)
            prompt = "Reply with OK."
            body = {"model": cfg.model}
            if cfg.protocol == "responses":
                body["input"] = [{"role": "user", "content": prompt}]
            else:
                body["messages"] = [{"role": "user", "content": prompt}]
            async with self._client(cfg, timeout) as client:
                async with client.stream("POST", cfg.endpoint, json=body, headers=headers) as response:
                    response.raise_for_status()
                    raw = bytearray()
                    async for chunk in response.aiter_bytes(chunk_size=8192):
                        raw.extend(chunk)
                        if len(raw) > 512 * 1024:
                            raise ValueError("Probe response exceeded the allowed size")
            if not isinstance(extract_text(cfg.protocol, json.loads(raw)), str):
                raise ValueError("Invalid probe response")
        except httpx.TimeoutException:
            raise BackendTimeout("Approval reviewer probe timed out") from None
        except httpx.HTTPStatusError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                raise BackendAuthError("Approval reviewer rejected the credential") from None
            raise BackendError("Approval reviewer probe failed") from None
        except httpx.TransportError:
            raise BackendConnectionError("Approval reviewer probe could not connect") from None
        except MissingCredential:
            raise
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            raise BackendError("Approval reviewer probe failed") from None
