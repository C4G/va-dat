"""Estimate request cost and enforce a shared cost guardrail across roles."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from processing_scripts.llm_client.client import is_openai_model
from vision_aid.evaluation.schemas import RoleCost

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


def format_usd(value: Decimal | str) -> str:
    """Format a dollar amount as plain decimal text without trailing zeros."""
    normalized = Decimal(value).normalize()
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


def api_key_for(model: str) -> str:
    """Resolve the provider API key for *model* from the environment or .env."""
    load_dotenv()
    env_var = "OPENAI_API_KEY" if is_openai_model(model) else "ANTHROPIC_API_KEY"
    key = os.environ.get(env_var, "").strip()
    if not key:
        raise ValueError(
            f"Missing required environment variable {env_var} for model {model!r}"
        )
    return key


def billable_usage(model: str, reported: Mapping[str, Any]) -> dict[str, int]:
    """Split usage into separately priced categories; OpenAI counts cached tokens inside input."""
    usage = {key: int(reported.get(key) or 0) for key in _RATE_KEYS}
    if is_openai_model(model):
        details = (reported.get("provider_usage") or {}).get(
            "prompt_tokens_details"
        ) or {}
        cached = int(details.get("cached_tokens") or usage["cached_input_tokens"] or 0)
        usage["cached_input_tokens"] = cached
        usage["input_tokens"] = max(0, usage["input_tokens"] - cached)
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
                (tokens[k] * Decimal(rates[r]) for k, r in _RATE_KEYS.items()),
                Decimal(0),
            )
            / MILLION
        )


@dataclass
class _RoleStats:
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Decimal = Decimal(0)


class BudgetTracker:
    """Tracks token usage and estimated USD cost across all evaluation roles."""

    def __init__(self, schedule: PriceSchedule, limit: Decimal) -> None:
        self.schedule = schedule
        self.limit = limit
        self._stats: dict[str, _RoleStats] = {}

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
    ) -> tuple[RoleCost, ...]:
        """Return formatted RoleCost entries for `(role, label, model)` tuples."""
        result: list[RoleCost] = []
        for role, label, model in role_specs:
            stats = self._stats.get(role, _RoleStats())
            result.append(
                RoleCost(
                    label=label,
                    model=model,
                    requests=stats.requests,
                    input_tokens=stats.input_tokens,
                    output_tokens=stats.output_tokens,
                    estimated_cost_usd=stats.cost_usd,
                )
            )
        return tuple(result)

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
        if self.total_cost >= self.limit:
            raise CostLimitReached(
                f"Cost guardrail of ${format_usd(self.limit)} reached before {role} request "
                f"(spent ${format_usd(self.total_cost)})"
            )
        result: dict[str, Any] = (
            client.call(prompt)
            if json_schema is None
            else client.call(prompt, json_schema=json_schema)
        )
        raw_usage = result.get("usage")
        billable = billable_usage(
            model, raw_usage if isinstance(raw_usage, Mapping) else {}
        )
        stats = self._stats.setdefault(role, _RoleStats())
        stats.requests += 1
        stats.input_tokens += billable["input_tokens"]
        stats.output_tokens += billable["output_tokens"]
        stats.cost_usd += self.schedule.estimate(model, billable)
        return result
