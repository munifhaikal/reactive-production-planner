"""Telemetry, secret-redacting logging filter, stage timers, and token cost helpers."""
from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from typing import Iterator

from planner.models import Trace

_SECRET_PATTERNS = [
    re.compile(r"(AIza[0-9A-Za-z\-_]{20,})"),
    re.compile(r"(sk-[0-9A-Za-z\-_]{16,})"),
    re.compile(r"(Bearer\s+[0-9A-Za-z\-_.=]+)", re.IGNORECASE),
    re.compile(r"((?:API_KEY|SECRET|PASSWORD|TOKEN)\s*[=:]\s*)([^\s,;\"']+)", re.IGNORECASE),
]


def redact_secrets(text: str) -> str:
    """Mask potential API keys, bearer tokens, and secret assignments in log strings."""
    if not text:
        return text
    out = text
    for pat in _SECRET_PATTERNS:
        if pat.groups >= 2:
            out = pat.sub(r"\1[REDACTED]", out)
        else:
            out = pat.sub("[REDACTED]", out)
    return out


class SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_secrets(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_secrets(a) if isinstance(a, str) else a for a in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    k: redact_secrets(v) if isinstance(v, str) else v
                    for k, v in record.args.items()
                }
        return True


def configure_logging(level: int = logging.INFO) -> logging.Logger:
    logger = logging.getLogger("kenari")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
        )
        handler.addFilter(SecretRedactingFilter())
        logger.addHandler(handler)
    logger.setLevel(level)
    return logger


class StageTimer:
    """Records millisecond durations for named planning stages."""

    def __init__(self) -> None:
        self.timings_ms: dict[str, float] = {}
        self._start = time.perf_counter()

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        t0 = time.perf_counter()
        try:
            yield
        finally:
            self.timings_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)

    def total_ms(self) -> float:
        return round((time.perf_counter() - self._start) * 1000.0, 2)


# Reference USD per 1M tokens (checked Dec 2026); used for cost estimation
MODEL_PRICING_USD_PER_1M: dict[str, dict[str, float]] = {
    "gemini-3.5-flash-lite": {"input": 0.10, "cached": 0.025, "output": 0.40},
    "gemini-4-hydrogen": {"input": 0.30, "cached": 0.075, "output": 1.20},
    "gemini-4-neon": {"input": 1.25, "cached": 0.31, "output": 5.00},
    "gpt-4o-mini": {"input": 0.15, "cached": 0.075, "output": 0.60},
    "fallback": {"input": 0.0, "cached": 0.0, "output": 0.0},
    "mock": {"input": 0.0, "cached": 0.0, "output": 0.0},
}


def estimate_trace_cost_usd(trace: Trace) -> float:
    pricing = MODEL_PRICING_USD_PER_1M.get(
        trace.model or "fallback",
        {"input": 0.10, "cached": 0.025, "output": 0.40},
    )
    uncached_input = max(0, trace.input_tokens - trace.cached_tokens)
    return (
        (uncached_input * pricing["input"])
        + (trace.cached_tokens * pricing["cached"])
        + (trace.output_tokens * pricing["output"])
    ) / 1_000_000.0
