"""Shared Gemini client: one JSON-in/JSON-out call with pacing and retry.

Env vars:
  GEMINI_API_KEY  — required
  LLM_MODEL       — optional model override (default: gemini-2.5-flash-lite)
"""
from __future__ import annotations

import json
import os
import re
import time

import requests

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-2.5-flash-lite"
TIMEOUT_S = 300
MAX_OUTPUT_TOKENS = 65536
MAX_ATTEMPTS = 4
MIN_INTERVAL_S = 6.0      # pacing between any two requests, retries included
BACKOFF_BASE_S = 10.0     # 10s, 20s, 40s — long enough to clear a per-minute quota
MAX_WAIT_S = 120.0
RETRY_STATUS = {408, 429, 500, 502, 503, 504}

_last_request_at: float | None = None


class LLMError(RuntimeError):
    """The call failed for good (retries exhausted or not retryable)."""


def model_name() -> str:
    # `or` rather than a .get default: an unset GitHub Actions variable arrives as "".
    return os.environ.get("LLM_MODEL", "").strip() or DEFAULT_MODEL


def _pace() -> None:
    global _last_request_at
    if _last_request_at is not None:
        wait = MIN_INTERVAL_S - (time.monotonic() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
    _last_request_at = time.monotonic()


def _server_delay(resp: requests.Response) -> float:
    """Delay the server asked for (Retry-After header or RetryInfo body), else 0."""
    header = resp.headers.get("Retry-After", "")
    if header.isdigit():
        return float(header)
    match = re.search(r'"retryDelay":\s*"([\d.]+)s"', resp.text)
    return float(match.group(1)) if match else 0.0


def _parse_response(payload: dict) -> dict:
    """Extract the JSON object from a generateContent response. ValueError if unusable."""
    candidates = payload.get("candidates") or []
    if not candidates:
        raise ValueError(f"no candidates (promptFeedback={payload.get('promptFeedback')})")
    finish = candidates[0].get("finishReason")
    if finish not in (None, "STOP"):
        raise ValueError(f"incomplete response (finishReason={finish})")
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
    data = json.loads(text)
    if not isinstance(data, dict):
        raise ValueError(f"expected a JSON object, got {type(data).__name__}")
    return data


def call_json(system: str, user: str, schema: dict, label: str) -> dict:
    """Send one prompt and return the parsed JSON object. Raises LLMError on failure."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise LLMError("GEMINI_API_KEY is not set")

    model = model_name()
    body = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "responseSchema": schema,
            "maxOutputTokens": MAX_OUTPUT_TOKENS,
        },
    }

    error = ""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        _pace()
        delay = 0.0
        try:
            resp = requests.post(
                f"{API_BASE}/models/{model}:generateContent",
                headers={"x-goog-api-key": api_key},
                json=body,
                timeout=TIMEOUT_S,
            )
            if resp.ok:
                payload = resp.json()
                data = _parse_response(payload)
                usage = payload.get("usageMetadata") or {}
                print(
                    f"[llm] {label}: ok model={model} attempt={attempt} "
                    f"in={usage.get('promptTokenCount', '?')} out={usage.get('candidatesTokenCount', '?')}",
                    flush=True,
                )
                return data
            error = f"HTTP {resp.status_code}: {resp.text[:500]}"
            # A spent daily quota will not recover within this run.
            if resp.status_code not in RETRY_STATUS or "PerDay" in resp.text:
                raise LLMError(f"{label}: {error} (model={model})")
            delay = _server_delay(resp)
        except (requests.RequestException, ValueError) as exc:
            error = f"{type(exc).__name__}: {exc}"

        print(f"[llm] {label}: attempt {attempt}/{MAX_ATTEMPTS} failed: {error}", flush=True)
        if attempt < MAX_ATTEMPTS:
            time.sleep(min(max(delay, BACKOFF_BASE_S * 2 ** (attempt - 1)), MAX_WAIT_S))

    raise LLMError(f"{label}: gave up after {MAX_ATTEMPTS} attempts (model={model}); last error: {error}")
