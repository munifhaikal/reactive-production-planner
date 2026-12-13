"""Provider-agnostic LLM client interface (Gemini, OpenAI-compatible, Mock, Disabled)."""
from __future__ import annotations

import json
import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

import httpx

from planner.config import Settings, get_settings
from planner.telemetry import redact_secrets

logger = logging.getLogger("kenari.llm")


class LLMUnavailableError(RuntimeError):
    """Raised when the LLM provider is unreachable, timed out, or disabled."""


@dataclass
class LLMResponse:
    raw_text: str
    parsed_json: dict[str, Any] | None
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    model: str
    duration_ms: float


class LLMClient(ABC):
    @property
    @abstractmethod
    def model_name(self) -> str:
        ...

    @abstractmethod
    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> LLMResponse:
        ...


class DisabledLLMClient(LLMClient):
    @property
    def model_name(self) -> str:
        return "fallback"

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> LLMResponse:
        raise LLMUnavailableError("LLM provider is disabled / fallback mode active.")


class GeminiLLMClient(LLMClient):
    """Google Gemini adapter using the official google-genai SDK."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        if not self.settings.gemini_api_key:
            raise LLMUnavailableError("GEMINI_API_KEY is not configured.")
        from google import genai

        self._genai = genai
        self._client = genai.Client(api_key=self.settings.gemini_api_key)

    @property
    def model_name(self) -> str:
        return self.settings.gemini_model

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> LLMResponse:
        t0 = time.perf_counter()
        try:
            interaction = self._client.interactions.create(
                model=self.model_name,
                input=user_prompt,
                system_instruction=system_prompt,
                store=False,
                response_format=json_schema,
                timeout=self.settings.llm_timeout_sec,
            )
            raw = interaction.output_text or ""
            usage = getattr(interaction, "usage", None)
            in_tok = int(getattr(usage, "total_input_tokens", 0) or getattr(usage, "input_tokens", 0) or 0)
            out_tok = int(getattr(usage, "total_output_tokens", 0) or getattr(usage, "output_tokens", 0) or 0)
            cached_tok = int(getattr(usage, "total_cached_tokens", 0) or getattr(usage, "cached_tokens", 0) or 0)
        except Exception as exc:
            # Clean fallback to models.generate_content if interactions structured output rejects schema
            logger.debug("interactions.create fallback to models.generate_content: %s", exc)
            try:
                from google.genai import types

                resp = self._client.models.generate_content(
                    model=self.model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        response_mime_type="application/json",
                        response_schema=json_schema,
                        temperature=0.0,
                        max_output_tokens=1024,
                    ),
                )
                raw = resp.text or ""
                um = getattr(resp, "usage_metadata", None)
                in_tok = int(getattr(um, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(um, "candidates_token_count", 0) or 0)
                cached_tok = int(getattr(um, "cached_content_token_count", 0) or 0)
            except Exception as exc2:
                raise LLMUnavailableError(f"Gemini call failed: {exc2}") from exc2

        dur = round((time.perf_counter() - t0) * 1000.0, 2)
        parsed = _safe_json_loads(raw)
        return LLMResponse(
            raw_text=raw,
            parsed_json=parsed,
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            model=self.model_name,
            duration_ms=dur,
        )


class OpenAICompatibleLLMClient(LLMClient):
    """OpenAI or OpenAI-compatible HTTP chat/completions adapter."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        if not self.settings.openai_api_key:
            raise LLMUnavailableError("OPENAI_API_KEY is not configured.")
        self._http = httpx.Client(
            base_url=self.settings.llm_base_url.rstrip("/"),
            timeout=max(float(self.settings.llm_timeout_sec), 15.0),
            headers={"Authorization": f"Bearer {self.settings.openai_api_key}"},
        )

    @property
    def model_name(self) -> str:
        return self.settings.openai_model

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> LLMResponse:
        t0 = time.perf_counter()
        full_system = (
            f"{system_prompt}\n\n"
            "Return valid JSON ONLY strictly matching this JSON Schema (no extra keys, exact field names):\n"
            f"{json.dumps(json_schema, separators=(',', ':'))}"
        )
        body: dict[str, Any] = {
            "model": self.model_name,
            "temperature": 0.0,
            "max_completion_tokens": 1024,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": full_system},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = self._http.post("/chat/completions", json=body)
            if resp.status_code == 400:
                err_txt = resp.text
                # Fallback if endpoint/model dislikes temperature=0.0 or max_completion_tokens
                retry_body = dict(body)
                if "temperature" in err_txt:
                    retry_body.pop("temperature", None)
                if "max_completion_tokens" in err_txt:
                    retry_body.pop("max_completion_tokens", None)
                    retry_body["max_tokens"] = 1024
                if retry_body != body:
                    resp = self._http.post("/chat/completions", json=retry_body)
            if resp.status_code >= 400:
                raise LLMUnavailableError(
                    f"OpenAI HTTP {resp.status_code}: {redact_secrets(resp.text[:300])}"
                )
            data = resp.json()
        except LLMUnavailableError:
            raise
        except Exception as exc:
            raise LLMUnavailableError(f"OpenAI-compatible call failed: {redact_secrets(str(exc))}") from exc

        raw = data["choices"][0]["message"]["content"] or ""
        usage = data.get("usage", {})
        in_tok = int(usage.get("prompt_tokens", 0))
        out_tok = int(usage.get("completion_tokens", 0))
        cached_tok = int((usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        dur = round((time.perf_counter() - t0) * 1000.0, 2)
        return LLMResponse(
            raw_text=raw,
            parsed_json=_safe_json_loads(raw),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=cached_tok,
            model=self.model_name,
            duration_ms=dur,
        )


class MockLLMClient(LLMClient):
    """Deterministic mock LLM client for reproducible tests & offline evaluation."""

    def __init__(
        self,
        canned_responses: list[str] | None = None,
        handler: Any = None,
    ) -> None:
        self._canned = list(canned_responses) if canned_responses else []
        self._handler = handler

    @property
    def model_name(self) -> str:
        return "mock-gemini-3.5-flash-lite"

    def extract_json(
        self,
        system_prompt: str,
        user_prompt: str,
        json_schema: dict[str, Any],
    ) -> LLMResponse:
        t0 = time.perf_counter()
        if self._canned:
            raw = self._canned.pop(0)
        elif self._handler is not None:
            raw = self._handler(system_prompt, user_prompt)
        else:
            raw = json.dumps({"facts": [], "hostile_detected": False, "hostile_reason": None})
        in_tok = max(120, len(system_prompt + user_prompt) // 4)
        out_tok = max(40, len(raw) // 4)
        dur = round((time.perf_counter() - t0) * 1000.0 + 2.5, 2)
        return LLMResponse(
            raw_text=raw,
            parsed_json=_safe_json_loads(raw),
            input_tokens=in_tok,
            output_tokens=out_tok,
            cached_tokens=int(in_tok * 0.45),
            model=self.model_name,
            duration_ms=dur,
        )


def _safe_json_loads(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    try:
        val = json.loads(text)
        return val if isinstance(val, dict) else None
    except json.JSONDecodeError:
        return None


def build_llm_client(settings: Settings | None = None, custom_mock: LLMClient | None = None) -> LLMClient:
    if custom_mock is not None:
        return custom_mock
    cfg = settings or get_settings()
    prov = cfg.llm_provider.lower().strip()
    if prov == "gemini":
        if not cfg.gemini_api_key:
            logger.warning("LLM_PROVIDER=gemini without GEMINI_API_KEY; falling back to DisabledLLMClient")
            return DisabledLLMClient()
        return GeminiLLMClient(cfg)
    if prov in ("openai", "openai-compatible"):
        if not cfg.openai_api_key:
            logger.warning("LLM_PROVIDER=openai without OPENAI_API_KEY; falling back to DisabledLLMClient")
            return DisabledLLMClient()
        return OpenAICompatibleLLMClient(cfg)
    if prov == "mock":
        return MockLLMClient()
    return DisabledLLMClient()
