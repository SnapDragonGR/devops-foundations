"""OpenAI-compatible stdlib HTTP client for local Strata/Qwen or cloud APIs."""

from __future__ import annotations

import http.client
import json
import socket
import time
from typing import Any
import urllib.error
import urllib.request

from .models import LLMResponse


class LLMOfflineError(RuntimeError):
    """Raised when the LLM endpoint is unreachable or times out mid-batch."""


class LLMHTTPError(RuntimeError):
    """Raised when the LLM endpoint responds with a non-retryable HTTP error."""


def normalize_base_url(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        raise ValueError("LLM base_url must not be empty")
    if not url.endswith("/v1"):
        url = f"{url}/v1"
    return url


def _is_response_format_error(status: int, body: str) -> bool:
    if status not in (400, 422):
        return False
    low = body.lower()
    return any(
        tok in low
        for tok in (
            "response_format",
            "json_object",
            "structured",
            "grammar",
            "unsupported parameter",
        )
    )


class OpenAICompatClient:
    """Minimal zero-dependency client for /v1/models and /v1/chat/completions."""

    def __init__(self, base_url: str, api_key: str = "") -> None:
        self.base_url = normalize_base_url(base_url)
        self.api_key = api_key.strip()

    def _headers(self, json_body: bool = False) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": "job-hunter/0.1",
        }
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def probe(self, timeout: float = 3.0) -> list[str]:
        """Probe GET /v1/models with a short timeout and return model IDs."""
        url = f"{self.base_url}/models"
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:300]
            raise LLMHTTPError(f"Probe HTTP {exc.code} from {url}: {body}") from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise LLMOfflineError(f"LLM endpoint unreachable at {url}: {exc}") from exc

        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMOfflineError(f"Invalid JSON from {url}: {exc}") from exc

        data = payload.get("data")
        if not isinstance(data, list):
            return []
        return [
            str(item["id"])
            for item in data
            if isinstance(item, dict) and item.get("id")
        ]

    def _post_chat(
        self,
        body: dict[str, Any],
        read_timeout: float,
    ) -> dict[str, Any]:
        url = f"{self.base_url}/chat/completions"
        encoded = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=encoded,
            headers=self._headers(json_body=True),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise LLMHTTPError(
                f"Chat HTTP {exc.code}: {err_body[:500]}"
            ) from exc
        except (
            urllib.error.URLError,
            TimeoutError,
            socket.timeout,
            OSError,
            http.client.HTTPException,
        ) as exc:
            raise LLMOfflineError(f"LLM request failed/timed out at {url}: {exc}") from exc

        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMHTTPError(f"Invalid JSON response body: {exc}") from exc

    def chat_json(
        self,
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int = 2048,
        temperature: float = 0.2,
        read_timeout: float = 180.0,
    ) -> LLMResponse:
        """Call /v1/chat/completions preferring response_format=json_object."""
        used_response_format = True
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "response_format": {"type": "json_object"},
        }

        t0 = time.monotonic()
        try:
            resp_json = self._post_chat(payload, read_timeout=read_timeout)
        except LLMHTTPError as exc:
            # Parse status code back out cleanly by inspecting message prefix.
            msg = str(exc)
            status = 0
            if msg.startswith("Chat HTTP "):
                parts = msg.split(":", 1)[0].split()
                if len(parts) >= 3 and parts[2].isdigit():
                    status = int(parts[2])
            if not _is_response_format_error(status, msg):
                raise
            used_response_format = False
            payload.pop("response_format", None)
            resp_json = self._post_chat(payload, read_timeout=read_timeout)

        latency = round(time.monotonic() - t0, 3)

        choices = resp_json.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            raw_content = message.get("content")
            if isinstance(raw_content, str):
                content = raw_content

        usage = resp_json.get("usage") if isinstance(resp_json.get("usage"), dict) else {}
        prompt_tokens = usage.get("prompt_tokens")
        completion_tokens = usage.get("completion_tokens")

        return LLMResponse(
            content=content,
            model=str(resp_json.get("model") or model),
            latency_s=latency,
            prompt_tokens=int(prompt_tokens) if isinstance(prompt_tokens, int) else None,
            completion_tokens=(
                int(completion_tokens) if isinstance(completion_tokens, int) else None
            ),
            used_response_format=used_response_format,
        )
