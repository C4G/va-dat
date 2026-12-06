"""Estimate request cost and enforce a shared cost guardrail across roles."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from processing_scripts.llm_client.client import is_openai_model
from processing_scripts.llm_client.presets import OPENAI_REASONING_MODELS

DEFAULT_SCHEDULE = Path(__file__).with_name("pricing.json")
MILLION = Decimal(1_000_000)
USAGE_KEYS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)
_RATE_KEYS = {
    "input_tokens": "input_per_million_usd",
    "cached_input_tokens": "cached_input_per_million_usd",
    "cache_creation_input_tokens": "cache_creation_input_per_million_usd",
    "output_tokens": "output_per_million_usd",
}


class CostLimitReached(Exception):
    """Raised when the shared --max-cost-usd guardrail is exhausted."""


def format_usd(value: Decimal | str) -> str:
    """Format a dollar amount as plain decimal text without trailing zeros."""
    normalized = Decimal(value).normalize()
    if normalized == 0:
        return "0"
    return format(normalized, "f")


def positive_cost(value: str) -> Decimal:
    """Parse --max-cost-usd, which must be a finite positive decimal."""
    try:
        amount = Decimal(value)
    except Exception as error:
        raise ValueError("Cost guardrail must be a positive decimal") from error
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Cost guardrail must be a positive decimal")
    return amount


def api_key_for(model: str) -> str:
    """Resolve the provider API key for *model* from the environment or .env."""
    load_dotenv()
    if is_openai_model(model):
        env_var = "OPENAI_API_KEY"
    else:
        env_var = "ANTHROPIC_API_KEY"
    key = os.environ.get(env_var, "").strip()
    if not key:
        raise ValueError(
            f"Missing required environment variable {env_var} for model {model!r}"
        )
    return key


def billable_usage(model: str, reported: Mapping[str, Any]) -> dict[str, int]:
    """Split usage into separately priced categories; OpenAI counts cached tokens inside input."""
    usage = {key: int(reported.get(key) or 0) for key in USAGE_KEYS}
    if model in OPENAI_REASONING_MODELS or is_openai_model(model):
        raw = reported.get("provider_usage") or {}
        details = raw.get("prompt_tokens_details") or {}
        cached = int(details.get("cached_tokens") or usage["cached_input_tokens"] or 0)
        cache_write = int(
            details.get("cache_write_tokens")
            or usage["cache_creation_input_tokens"]
            or 0
        )
        usage["cached_input_tokens"] = cached
        usage["cache_creation_input_tokens"] = cache_write
        usage["input_tokens"] = max(0, usage["input_tokens"] - cached - cache_write)
    return usage


@dataclass(frozen=True)
class PriceSchedule:
    """Bundled model rates for estimating request costs."""

    data: dict[str, Any]

    @classmethod
    def load(cls, path: Path = DEFAULT_SCHEDULE) -> PriceSchedule:
        """Load a price schedule JSON file."""
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
            raise TypeError("Price schedule must contain a models object.")
        return cls(data=data)

    @property
    def version(self) -> str:
        """Return the schedule's version string."""
        return str(self.data["version"])

    @property
    def price_description(self) -> str:
        """Describe when the prices were captured."""
        captured = self.data.get("captured_at") or self.data.get("published_at")
        return f"published prices captured on {captured}"

    def model_rates(self, model: str) -> dict[str, Any]:
        """Return the base rate table for *model*."""
        try:
            return self.data["models"][model]
        except KeyError as error:
            raise ValueError(
                f"No versioned pricing exists for model {model!r}."
            ) from error

    def rate_summary(self, model: str) -> str:
        """Return a compact human-readable rate summary for *model*."""
        rates = self.model_rates(model)
        return (
            f"${rates['input_per_million_usd']}/M input, "
            f"${rates['output_per_million_usd']}/M output"
        )

    def estimate(self, model: str, usage: Mapping[str, int | None]) -> Decimal:
        """Price one request, using long-context rates above their threshold."""
        rates = self.model_rates(model)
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
                (
                    tokens[key] * Decimal(rates[rate])
                    for key, rate in _RATE_KEYS.items()
                ),
                Decimal(0),
            )
            / MILLION
        )


class BudgetTracker:
    """Tracks token usage and estimated USD cost across all evaluation roles."""

    def __init__(self, schedule: PriceSchedule, limit: Decimal) -> None:
        self.schedule = schedule
        self.limit = limit
        self._cost_by_role: dict[str, Decimal] = {}
        self._usage_by_role: dict[str, dict[str, int]] = {}
        self._requests_by_role: dict[str, int] = {}

    @property
    def total_cost(self) -> Decimal:
        """Return total estimated USD spent across all roles so far."""
        return sum(self._cost_by_role.values(), Decimal(0))

    def cost_for(self, role: str) -> Decimal:
        """Return estimated USD spent by *role*."""
        return self._cost_by_role.get(role, Decimal(0))

    def usage_for(self, role: str) -> dict[str, int]:
        """Return cumulative token usage for *role*."""
        return dict(self._usage_by_role.get(role, {key: 0 for key in USAGE_KEYS}))

    def requests_for(self, role: str) -> int:
        """Return number of requests sent by *role*."""
        return self._requests_by_role.get(role, 0)

    def check_before_request(self, role: str) -> None:
        """Raise CostLimitReached if the shared guardrail has been reached."""
        if self.total_cost >= self.limit:
            raise CostLimitReached(
                f"Cost guardrail of ${format_usd(self.limit)} reached before {role} request "
                f"(spent ${format_usd(self.total_cost)})"
            )

    def record(
        self, role: str, model: str, reported_usage: Mapping[str, Any] | None
    ) -> Decimal:
        """Record one request's usage and cost under *role*."""
        reported = reported_usage or {}
        billable = billable_usage(model, reported)
        cost = self.schedule.estimate(model, billable)
        self._cost_by_role[role] = self._cost_by_role.get(role, Decimal(0)) + cost
        role_usage = self._usage_by_role.setdefault(
            role, {key: 0 for key in USAGE_KEYS}
        )
        for key in USAGE_KEYS:
            role_usage[key] += billable[key]
        self._requests_by_role[role] = self._requests_by_role.get(role, 0) + 1
        return cost

    def call_client(
        self,
        *,
        role: str,
        model: str,
        client: Any,
        prompt: str,
        json_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Enforce budget, invoke *client.call*, and record usage under *role*."""
        self.check_before_request(role)
        result: dict[str, Any]
        try:
            if json_schema is None:
                result = client.call(prompt)
            else:
                result = client.call(prompt, json_schema=json_schema)
        except Exception as exc:  # noqa: BLE001
            result = {
                "success": False,
                "response": None,
                "usage": {},
                "error": str(exc),
            }
        raw_usage = result.get("usage")
        usage = raw_usage if isinstance(raw_usage, Mapping) else None
        self.record(role, model, usage)
        return result
