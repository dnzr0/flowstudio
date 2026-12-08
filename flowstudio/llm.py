"""Gemini through its REST API (no SDK: fewer dependencies, simpler to package into an .exe)."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Callable

import requests

log = logging.getLogger("flowstudio")

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
RETRY_DELAYS = (3, 8, 20)
_TRANSIENT_STATUS = re.compile(r"\b(429|500|502|503|504)\b")
_TRANSIENT_WORDS = ("unavailable", "overloaded", "high demand", "rate limit", "timed out", "timeout", "temporarily")
_BILLING_WORDS = ("no credits", "out of credits", "insufficient_quota", "credit balance", "billing", "quota")


class LLMError(RuntimeError):
    pass


class PlanParseError(ValueError):
    pass


def is_billing_problem(exc: BaseException) -> bool:
    return any(w in str(exc).lower() for w in _BILLING_WORDS)


def is_transient(exc: BaseException) -> bool:
    if is_billing_problem(exc):  # a 429 can also mean "no credits left": waiting does not help
        return False
    text = str(exc).lower()
    return bool(_TRANSIENT_STATUS.search(text)) or any(w in text for w in _TRANSIENT_WORDS)


def call_with_retry(call: Callable, label: str):
    for delay in (*RETRY_DELAYS, None):
        try:
            return call()
        except Exception as exc:
            if delay is None or not is_transient(exc):
                raise LLMError(f"{label} request failed: {exc}") from exc
            log.warning("%s is busy (%s); retrying in %d s", label, str(exc)[:120], delay)
            time.sleep(delay)


def extract_json(text: str) -> dict:
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip(), flags=re.I)
    try:
        data = json.loads(t)
    except json.JSONDecodeError:
        start, end = t.find("{"), t.rfind("}")
        if start == -1 or end <= start:
            raise PlanParseError("no JSON object found in the model output") from None
        try:
            data = json.loads(t[start : end + 1])
        except json.JSONDecodeError as exc:
            raise PlanParseError(f"invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise PlanParseError("the JSON must be an object")
    return data


def _model_missing(exc: BaseException) -> bool:
    text = str(exc).lower()
    return "404" in text or "not found" in text or "is not supported" in text


class GeminiClient:
    """Quotas are counted per project AND per model, so when one model is used up the next one in the list is tried
    (a model name that does not exist is skipped the same way)."""

    name = "gemini"

    def __init__(self, api_key: str, model: str, fallbacks=()):
        if not api_key:
            raise LLMError("Gemini API key is not set (Settings).")
        if not model:
            raise LLMError("Gemini model is not set (Settings).")
        self.api_key = api_key
        self.models = list(dict.fromkeys(m for m in [model, *fallbacks] if m))
        self.model = self.models[0]

    def generate_json(self, system: str, user: str) -> str:
        last: LLMError | None = None
        for model in self.models:
            try:
                return self._generate(model, system, user)
            except LLMError as exc:
                if not (is_billing_problem(exc) or _model_missing(exc)):
                    raise
                last = exc
                log.warning("Gemini model %s unavailable (%s); trying the next one", model, str(exc)[:100])
        raise LLMError(f"{last} [models tried: {', '.join(self.models)}]")

    def _generate(self, model: str, system: str, user: str) -> str:
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }

        def call() -> str:
            r = requests.post(
                GEMINI_URL.format(model=model),
                headers={"x-goog-api-key": self.api_key, "Content-Type": "application/json"},
                json=body,
                timeout=180,
            )
            if r.status_code != 200:
                raise RuntimeError(f"{r.status_code} {r.text[:300]}")
            try:
                parts = r.json()["candidates"][0]["content"]["parts"]
                return "".join(p.get("text", "") for p in parts)
            except (KeyError, IndexError, TypeError, ValueError):
                raise RuntimeError("Gemini returned no text (the answer may have been blocked)") from None

        text = call_with_retry(call, "Gemini")
        if not text:
            raise LLMError("Gemini returned an empty answer.")
        return text
