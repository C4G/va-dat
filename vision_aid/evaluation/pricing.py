"""Estimate request cost, manage LLM clients, and enforce a shared cost guardrail."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from processing_scripts.llm_client.client import is_openai_model
from processing_scripts.llm_client.presets import MODEL_PRESETS
from processing_scripts.llm_client.request import LLMRequestClient

DEFAULT_SCHEDULE = Path(__file__).with_name("pricing.json")
MILLION = Decimal(1_000_000)
_RATE_KEYS = {
    "input_tokens": "input_per_million_usd",
    "cached_input_tokens": "cached_input_per_million_usd",
    "cache_creation_input_tokens": "cache_creation_input_per_million_usd",
    "output_tokens": "output_per_million_usd",
}


class CostLimitReached(Exception):
    """Raised when the shared --max-cost-usd guardrail is exhausted."""


_MAX_USD_QUANTUM = Decimal("0.00000001")


def format_usd(value: Decimal | str) -> str:
    """Format a dollar amount as plain decimal text, capped at 8 decimal places."""
    rounded = Decimal(value).quantize(_MAX_USD_QUANTUM, rounding=ROUND_HALF_UP)
    normalized = rounded.normalize()
    return "0" if normalized == 0 else format(normalized, "f")


def positive_cost(value: str) -> Decimal:
    """Parse --max-cost-usd, which must be a finite positive decimal."""
    try:
        amount = Decimal(value)
    except Exception as error:
        raise ValueError("Cost guardrail must be a positive decimal") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Cost guardrail must be a positive decimal")
    return amount


def _api_key_for(model: str) -> str:
    """Resolve the provider API key for *model* from the environment or .env."""
    load_dotenv()
    env_var = "OPENAI_API_KEY" if is_openai_model(model) else "ANTHROPIC_API_KEY"
    key = os.environ.get(env_var, "").strip()
    if not key:
        raise ValueError(
            f"Missing required environment variable {env_var} for model {model!r}"
        )
    return key


@dataclass
class _RoleStats:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)


class BudgetTracker:
    """Owns model pricing, LLMRequestClient lifecycle, and the shared cost guardrail."""

    def __init__(
        self, limit: Decimal, schedule_path: Path = DEFAULT_SCHEDULE
    ) -> None:
        data = json.loads(schedule_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
            raise TypeError("Price schedule must contain a models object.")
        self._schedule = data
        self.limit = limit
        self._stats: dict[str, _RoleStats] = {}
        self._clients: dict[str, LLMRequestClient] = {}

    @property
    def pricing_version(self) -> str:
        """Return the schedule's version string."""
        return str(self._schedule["version"])

    @property
    def price_description(self) -> str:
        """Describe when the prices were captured."""
        captured = self._schedule.get("captured_at") or self._schedule.get(
            "published_at"
        )
        return f"published prices captured on {captured}"

    def _model_rates(self, model: str) -> dict[str, Any]:
        try:
            return self._schedule["models"][model]
        except KeyError as error:
            raise ValueError(
                f"No versioned pricing exists for model {model!r}."
            ) from error

    def rate_summary(self, model: str) -> str:
        """Return a compact human-readable rate summary for *model*."""
        rates = self._model_rates(model)
        return (
            f"${rates['input_per_million_usd']}/M input, "
            f"${rates['output_per_million_usd']}/M output"
        )

    def ensure_client(self, model: str) -> LLMRequestClient:
        """Validate preset/pricing and return a cached LLMRequestClient for *model*."""
        if model not in MODEL_PRESETS:
            raise ValueError(f"Unsupported model preset: {model!r}")
        self._model_rates(model)
        client = self._clients.get(model)
        if client is None:
            client = LLMRequestClient(
                api_key=_api_key_for(model),
                request_config=MODEL_PRESETS[model],
                max_retries=0,
            )
            self._clients[model] = client
        return client

    def _estimate(self, model: str, usage: Mapping[str, int]) -> Decimal:
        rates = self._model_rates(model)
        tokens = {key: Decimal(usage.get(key) or 0) for key in _RATE_KEYS}
        upper = rates.get("long_context")
        if (
            upper
            and sum(tokens.values()) - tokens["output_tokens"]
            > upper["above_input_tokens"]
        ):
            rates = upper
        return (
            sum(
                (tokens[k] * Decimal(rates[r]) for k, r in _RATE_KEYS.items()),
                Decimal(0),
            )
            / MILLION
        )

    @property
    def total_cost(self) -> Decimal:
        """Return total estimated USD spent across all roles so far."""
        return sum((s.cost_usd for s in self._stats.values()), Decimal(0))

    def cost_for(self, role: str) -> Decimal:
        """Return estimated USD spent by *role*."""
        stats = self._stats.get(role)
        return stats.cost_usd if stats is not None else Decimal(0)

    def role_costs(
        self, role_specs: Sequence[tuple[str, str, str]]
    ) -> tuple[dict[str, Any], ...]:
        """Return formatted role cost records for `(role, label, model)` tuples."""
        return tuple(
            {
                "label": label,
                "model": model,
                "requests": stats.requests,
                "input_tokens": stats.input_tokens,
                "output_tokens": stats.output_tokens,
                "estimated_cost_usd": stats.cost_usd,
            }
            for role, label, model in role_specs
            for stats in (self._stats.get(role, _RoleStats()),)
        )

    def call(
        self,
        *,
        role: str,
        model: str,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enforce budget, invoke the model's LLMRequestClient, and record usage."""
        if self.total_cost >= self.limit:
            raise CostLimitReached(
                f"Cost guardrail of ${format_usd(self.limit)} reached before {role} request "
                f"(spent ${format_usd(self.total_cost)})"
            )
        client = self.ensure_client(model)
        result: dict[str, Any] = (
            client.call(prompt)
            if json_schema is None
            else client.call(prompt, json_schema=json_schema)
        )
        raw_usage = result.get("usage")
        reported = raw_usage if isinstance(raw_usage, Mapping) else {}
        usage = {key: int(reported.get(key) or 0) for key in _RATE_KEYS}
        if is_openai_model(model):
            usage["input_tokens"] = max(
                0, usage["input_tokens"] - usage["cached_input_tokens"]
            )
        stats = self._stats.setdefault(role, _RoleStats())
        stats.requests += 1
        stats.input_tokens += usage["input_tokens"]
        stats.output_tokens += usage["output_tokens"]
        stats.cost_usd += self._estimate(model, usage)
        return result
