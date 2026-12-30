"""One structured question to a local or paid model, with hard limits around it."""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

from ..config import ConfigError, ResearchConfig

MILLION = Decimal(1_000_000)
# Dollars per million tokens (input, output), checked 2026-12-30 for prompts up
# to 100K tokens. A model that is not listed is refused: its cost is unknown.
PRICES = {
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50")),
    "claude-sonnet-5-6": (Decimal(2), Decimal(10)),
    "claude-opus-5-6": (Decimal(4), Decimal(20)),
}
MAX_OUTPUT_TOKENS = 4000  # includes any thinking, so this also caps the cost
MAX_PROMPT_CHARACTERS = 20_000
LOCAL_CONTEXT = 12_288
TIMEOUT_SECONDS = 600  # a small model on a laptop can take minutes


class ModelError(RuntimeError):
    """The model could not be reached or gave an unusable answer."""


class LimitReached(RuntimeError):
    """One of the user's limits would be passed, so no call was made."""


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(description="One short factual sentence, based only on the cited articles")
    articles: list[str] = Field(description="Labels of the supporting articles, such as A1")


class Notes(BaseModel):
    """Notes on recent news about one stock or fund."""

    model_config = ConfigDict(extra="forbid")
    tone: Literal["positive", "negative", "mixed", "neutral", "unclear"] = Field(
        description="Overall tone of the articles towards the company or fund")
    points: list[Point] = Field(description="The most important facts, at most five")


@dataclass(frozen=True)
class Answer:
    notes: Notes
    cost: Decimal


def highest_cost(config: ResearchConfig, prompt: str) -> Decimal:
    """An upper estimate: far fewer characters per token than real text has."""
    if config.provider != "anthropic":
        return Decimal(0)
    if config.model not in PRICES:
        raise ConfigError(f"unknown price for {config.model!r}; use one of {', '.join(PRICES)}")
    per_input, per_output = PRICES[config.model]
    tokens_in = Decimal(len(prompt.encode())) / 2 + 2000  # the answer format is sent too
    return (tokens_in * per_input + MAX_OUTPUT_TOKENS * per_output) / MILLION


class Usage:
    """A running record of calls. The highest cost is written before each call and
    replaced by the real one afterwards, so a crash can only overstate spending."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _rows(self) -> dict[str, dict[str, Any]]:
        rows: dict[str, dict[str, Any]] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                row = json.loads(line)
                rows.setdefault(row["id"], {}).update(row)
        return rows

    def _append(self, row: dict[str, str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row) + "\n")

    def month_cost(self, now: datetime) -> Decimal:
        month = now.astimezone(UTC).strftime("%Y-%m")
        return sum((Decimal(r["cost"]) for r in self._rows().values()
                    if r["at"].startswith(month)), Decimal(0))

    def reserve(self, config: ResearchConfig, cost: Decimal, now: datetime) -> str:
        day = now.astimezone(UTC).date().isoformat()
        calls = sum(r["at"].startswith(day) for r in self._rows().values())
        if calls >= config.max_calls_per_day:
            raise LimitReached(f"daily limit of {config.max_calls_per_day} AI calls reached")
        spent = self.month_cost(now)
        if cost and spent + cost > config.monthly_cost_limit:
            raise LimitReached(
                f"this call could cost up to ${cost:.4f}, with ${spent:.4f} of the "
                f"${config.monthly_cost_limit} monthly limit already used")
        call = uuid.uuid4().hex
        self._append({"id": call, "at": now.astimezone(UTC).isoformat(), "model": config.model,
                      "cost": str(cost)})
        return call

    def settle(self, call: str, cost: Decimal) -> None:
        self._append({"id": call, "cost": str(cost)})


def ask(
    config: ResearchConfig, system: str, prompt: str, usage: Usage, now: datetime,
    base_url: str | None = None,
) -> Answer:
    if len(system) + len(prompt) > MAX_PROMPT_CHARACTERS:
        raise LimitReached("the articles are too long for one question")
    cost = highest_cost(config, system + prompt)
    model = _chat_model(config, base_url)  # before reserving: a bad setup costs nothing
    call = usage.reserve(config, cost, now)
    try:
        reply = model.with_structured_output(
            Notes, method="json_schema", include_raw=True
        ).invoke([("system", system), ("human", prompt)])
    except Exception as exc:  # each provider library has its own error types
        raise ModelError(_explain(config, exc)) from None
    raw = reply["raw"]
    if config.provider == "anthropic" and raw is not None and raw.usage_metadata:
        per_input, per_output = PRICES[config.model]
        cost = (raw.usage_metadata["input_tokens"] * per_input
                + raw.usage_metadata["output_tokens"] * per_output) / MILLION
        usage.settle(call, cost)
    if reply["parsing_error"] or not isinstance(reply["parsed"], Notes):
        raise ModelError("the answer did not have the required format")
    return Answer(reply["parsed"], cost)


def _chat_model(config: ResearchConfig, base_url: str | None) -> Any:
    # LangChain can send every prompt to an outside logging service. Never do that.
    for name in ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING_V2"):
        os.environ[name] = "false"
    try:
        if config.provider == "ollama":
            from langchain_ollama import ChatOllama

            url = base_url or os.environ.get("OLLAMA_BASE_URL", "").strip() \
                or "http://localhost:11434"
            if urlparse(url).hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ConfigError("OLLAMA_BASE_URL must point to this computer")
            return ChatOllama(
                model=config.model, base_url=url, temperature=0, reasoning=False,
                num_ctx=LOCAL_CONTEXT, num_predict=MAX_OUTPUT_TOKENS,
                client_kwargs={"timeout": TIMEOUT_SECONDS})
        if config.provider == "anthropic":
            from langchain_anthropic import ChatAnthropic

            key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            if not key:
                raise ConfigError("ANTHROPIC_API_KEY must be set in .env")
            # No automatic retries: each attempt has to pass the limits itself.
            return ChatAnthropic(
                model=config.model, api_key=key, max_tokens=MAX_OUTPUT_TOKENS, max_retries=0,
                timeout=120, thinking={"type": "adaptive"}, output_config={"effort": "low"},
                base_url=base_url or "https://api.anthropic.com")
    except ImportError:
        raise ConfigError('AI libraries are missing; run: pip install -e ".[research]"') from None
    raise ConfigError("research.provider is none; choose ollama or anthropic in settings.yaml")


def _explain(config: ResearchConfig, exc: Exception) -> str:
    """Never the provider's own message: it could repeat a key or the prompt."""
    status = getattr(exc, "status_code", None)
    if config.provider == "ollama":
        if status == 404:
            return f"Ollama does not have this model; run: ollama pull {config.model}"
        if isinstance(exc, ConnectionError) or "Connect" in type(exc).__name__:
            return "Ollama is not running on this computer"
    if status in (401, 403):
        return "the Anthropic key was refused"
    return f"the model call failed ({type(exc).__name__}{f', HTTP {status}' if status else ''})"
