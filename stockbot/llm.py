"""One thin wrapper around the Claude API: structured JSON out, usage and cost tracked."""
from __future__ import annotations

import json
from dataclasses import dataclass, field

FALLBACK_BETA = "server-side-fallback-2026-07-01"


class LLMError(Exception):
    """The call failed in a way that should stop the run (auth, network, limits, bad output)."""


class LLMBudget(LLMError):
    """The token cap for one run is reached: finish with what is done and hold the rest over."""


class LLMRefusal(Exception):
    """The model declined. The caller turns this into a flag for a person."""


@dataclass
class Usage:
    calls: list[dict] = field(default_factory=list)

    def add(self, role: str, model: str, usage) -> None:
        self.calls.append({
            "role": role,
            "model": model,
            "input": getattr(usage, "input_tokens", 0) or 0,
            "output": getattr(usage, "output_tokens", 0) or 0,
            "cache_write": getattr(usage, "cache_creation_input_tokens", 0) or 0,
            "cache_read": getattr(usage, "cache_read_input_tokens", 0) or 0,
        })

    def total_tokens(self) -> int:
        return sum(c["input"] + c["output"] + c["cache_write"] + c["cache_read"] for c in self.calls)

    def summary(self, prices: dict) -> dict:
        by_role: dict[str, dict] = {}
        for call in self.calls:
            row = by_role.setdefault(call["role"], {"calls": 0, "input": 0, "output": 0, "cache_write": 0, "cache_read": 0, "cost_usd": 0.0})
            row["calls"] += 1
            price = prices.get(call["model"], {})
            for key in ("input", "output", "cache_write", "cache_read"):
                row[key] += call[key]
                row["cost_usd"] += call[key] * price.get(key, 0.0) / 1_000_000
        for row in by_role.values():
            row["cost_usd"] = round(row["cost_usd"], 4)
        total = {
            "calls": len(self.calls),
            "input": sum(r["input"] + r["cache_write"] + r["cache_read"] for r in by_role.values()),
            "output": sum(r["output"] for r in by_role.values()),
            "cost_usd": round(sum(r["cost_usd"] for r in by_role.values()), 4),
        }
        return {"total": total, "by_role": by_role}


class ClaudeLLM:
    """Calls Claude. No tools are ever given to the model: it can only return JSON."""

    def __init__(self, config: dict):
        import anthropic  # imported here so tests never need the SDK or a key

        self._anthropic = anthropic
        self.client = anthropic.Anthropic()
        self.config = config
        self.usage = Usage()

    def call(self, role: str, task: str, system: str, data: dict, schema: dict) -> dict:
        settings = self.config["models"][role]
        cap = self.config.get("max_tokens_per_run")
        if cap and self.usage.total_tokens() > cap:
            raise LLMBudget(f"token cap for one run reached ({cap})")
        request = dict(
            model=settings["model"],
            max_tokens=settings.get("max_tokens", 8000),
            system=[{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": "<data>\n" + json.dumps(data, ensure_ascii=False, indent=1).replace("<", "\\u003c") + "\n</data>"}],
            output_config={"effort": settings.get("effort", "medium"), "format": {"type": "json_schema", "schema": schema}},
        )
        anthropic = self._anthropic
        try:
            if self.config.get("refusal_fallback", True):
                response = self.client.beta.messages.create(betas=[FALLBACK_BETA], fallbacks="default", **request)
            else:
                response = self.client.messages.create(**request)
        except TypeError as exc:  # the SDK raises this when no credentials are configured at all
            raise LLMError("no Claude API key found: put ANTHROPIC_API_KEY in .env") from exc
        except anthropic.AuthenticationError as exc:
            raise LLMError("Claude API key is missing or invalid") from exc
        except anthropic.RateLimitError as exc:
            raise LLMError("Claude API rate limit, still limited after retries") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Claude API error {exc.status_code}: {exc.message}") from exc
        except anthropic.APIConnectionError as exc:
            raise LLMError("cannot reach the Claude API") from exc
        except anthropic.AnthropicError as exc:  # e.g. no credentials configured at all
            raise LLMError(f"Claude client error: {exc}") from exc
        self.usage.add(role, settings["model"], response.usage)
        if response.stop_reason == "refusal":
            raise LLMRefusal(f"{role}/{task}: the model declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError(f"{role}/{task}: output was cut off at max_tokens")
        text = next((b.text for b in response.content if b.type == "text"), None)
        if text is None:
            raise LLMError(f"{role}/{task}: no text in the response")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise LLMError(f"{role}/{task}: response was not valid JSON") from exc
