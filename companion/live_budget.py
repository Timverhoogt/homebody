"""Host-side monthly ceiling for GPT-Live spending. Numbers only, never conversation content.

This is an estimate from list prices, not a bill: OpenAI's own usage page stays authoritative.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

_LOGGER = logging.getLogger(__name__)
AUDIO_USD_PER_SECOND = 0.05 / 60
VIDEO_USD_PER_SECOND = 0.02 / 60  # on top of audio: $0.07 a minute while video is shared
WEB_SEARCH_USD = 0.01  # hosted web search, per search
# USD per token (input, output) for the direct API models Everyday may use.
TEXT_PRICES = {
    "gpt-6-sol": (2.0e-6, 10.0e-6),
    "gpt-6-luna": (0.1e-6, 0.5e-6),
    "gpt-4.1-mini": (0.4e-6, 1.6e-6),
}


class BudgetExceeded(RuntimeError):
    """The household's own monthly ceiling is reached; nothing was sent to the provider."""


class LiveBudget:
    def __init__(self, path: Path | None = None, limit_usd: float = 0.0, *, zone: str = "", clock=time.time) -> None:
        self.path, self.limit, self._clock = path, max(0.0, float(limit_usd)), clock
        self._zone = ZoneInfo(zone) if zone else None
        self._data: dict[str, Any] = {}
        if path is not None:
            try:
                loaded = json.loads(path.read_text())
                self._data = loaded if isinstance(loaded, dict) else {}
            except (OSError, ValueError):
                self._data = {}

    @classmethod
    def from_env(cls) -> LiveBudget:
        raw = os.getenv("HOMEBODY_MONTHLY_LIMIT_USD", "").strip()
        path = os.getenv("HOMEBODY_USAGE_FILE", "").strip()
        return cls(Path(path) if path else None, float(raw) if raw else 0.0,
                   zone=os.getenv("REACHY_EVERYDAY_TIMEZONE", "").strip())

    def _month(self) -> str:
        return datetime.fromtimestamp(self._clock(), self._zone).strftime("%Y-%m")

    def spent(self) -> float:
        value = self._data.get(self._month())
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0

    def require(self) -> None:
        if self.limit and self.spent() >= self.limit:
            raise BudgetExceeded("monthly limit reached")

    def _add(self, usd: float) -> None:
        if not usd > 0:
            return
        self._data[self._month()] = round(self.spent() + usd, 6)
        for old in sorted(self._data)[:-13]:
            del self._data[old]
        if self.path is None:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            handle, name = tempfile.mkstemp(dir=self.path.parent, prefix=".usage-")
            with os.fdopen(handle, "w") as out:
                json.dump(self._data, out)
            os.replace(name, self.path)
        except OSError as exc:
            _LOGGER.warning("Could not save the monthly usage estimate (%s)", type(exc).__name__)

    def add_live(self, *, seconds: float, video_seconds: float = 0) -> None:
        self._add(max(0.0, seconds) * AUDIO_USD_PER_SECOND + max(0.0, video_seconds) * VIDEO_USD_PER_SECOND)

    def add_text(self, model: str, usage: object) -> None:
        prices = TEXT_PRICES.get(model)
        if prices is None or not isinstance(usage, dict):
            return
        tokens = [usage.get("prompt_tokens"), usage.get("completion_tokens")]
        if all(type(t) is int and t >= 0 for t in tokens):
            searches = usage.get("web_searches")
            web = searches * WEB_SEARCH_USD if type(searches) is int and searches > 0 else 0.0
            self._add(tokens[0] * prices[0] + tokens[1] * prices[1] + web)

    def status(self) -> dict[str, object]:
        return {
            "limit_usd": self.limit or None,
            "estimated_usd": round(self.spent(), 2),
            "reached": bool(self.limit and self.spent() >= self.limit),
            "basis": "estimate from list prices; OpenAI's usage page is authoritative",
        }
