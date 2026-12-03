"""Model providers: the only place that knows how to call a model.

The reviewer and the eval harness use the `ModelProvider` interface, so switching models is a
configuration change (eval/config/models.yaml, or REVIEWER_MODEL for the gate).
"""
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

MAX_TOKENS = 16000
API_KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY"}


class ProviderConfigError(Exception):
    """The provider configuration is incomplete or invalid."""


@dataclass
class Generation:
    text: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None  # None means unknown, never free
    latency_s: float = 0.0
    model_version: str | None = None


class ModelProvider(Protocol):
    def generate(self, messages: list[dict]) -> Generation: ...
    def model_name(self) -> str: ...
    def model_version(self) -> str | None: ...
    def provider_name(self) -> str: ...


def _litellm_completion(**kwargs):
    import litellm  # imported lazily: deterministic-only runs do not need it

    return litellm.completion(**kwargs)


def _litellm_cost(response) -> float | None:
    try:
        import litellm

        return litellm.completion_cost(completion_response=response)
    except Exception:  # unknown model pricing must not fail the review
        return None


class LiteLLMProvider:
    """Any model LiteLLM can reach: Anthropic, or an OpenAI-compatible server through `api_base`."""

    def __init__(self, model: str, provider: str | None = None, api_base: str | None = None,
                 api_key: str | None = None, max_tokens: int = MAX_TOKENS, timeout_s: float | None = None,
                 pricing: dict | None = None, completion: Callable = _litellm_completion):
        self._model = model
        self._provider = provider or (model.split("/", 1)[0] if "/" in model else "litellm")
        self._pricing = pricing
        self._completion = completion
        # No temperature or response_format: current Claude models reject them (ADR-004).
        options = {"max_tokens": max_tokens, "api_base": api_base, "api_key": api_key, "timeout": timeout_s}
        self._options = {k: v for k, v in options.items() if v is not None}
        self._version: str | None = None

    def generate(self, messages: list[dict]) -> Generation:
        start = time.monotonic()
        response = self._completion(model=self._model, messages=messages, **self._options)
        latency = time.monotonic() - start
        usage = getattr(response, "usage", None)
        tokens_in = getattr(usage, "prompt_tokens", 0) or 0
        tokens_out = getattr(usage, "completion_tokens", 0) or 0
        self._version = getattr(response, "model", None) or self._version
        return Generation(
            text=response.choices[0].message.content or "", input_tokens=tokens_in, output_tokens=tokens_out,
            cost_usd=self._cost(response, tokens_in, tokens_out), latency_s=latency, model_version=self._version,
        )

    def _cost(self, response, tokens_in: int, tokens_out: int) -> float | None:
        if self._pricing is None:
            return _litellm_cost(response)
        return (tokens_in * self._pricing["input_per_mtok"] + tokens_out * self._pricing["output_per_mtok"]) / 1e6

    def model_name(self) -> str:
        return self._model

    def model_version(self) -> str | None:
        """Model identifier reported by the API in the last response."""
        return self._version

    def provider_name(self) -> str:
        return self._provider


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ProviderConfigError(f"environment variable {name} is not set")
    return value


def build_provider(config: dict, completion: Callable = _litellm_completion) -> LiteLLMProvider:
    """Builds a provider from one entry of eval/config/models.yaml. Fails early on missing settings."""
    kind = config.get("provider")
    model = config.get("model") or (_required_env(config["model_env"]) if config.get("model_env") else None)
    if not model:
        raise ProviderConfigError("a model entry needs `model` or `model_env`")
    common = {"provider": kind, "max_tokens": config.get("max_tokens", MAX_TOKENS),
              "timeout_s": config.get("timeout_s"), "pricing": config.get("pricing"), "completion": completion}
    if kind == "anthropic":
        _required_env(API_KEY_ENV["anthropic"])  # LiteLLM reads it from the environment
        return LiteLLMProvider(f"anthropic/{model}", **common)
    if kind == "openai-compatible":
        return LiteLLMProvider(f"openai/{model}", api_base=_required_env(config["base_url_env"]),
                               api_key=_required_env(config["api_key_env"]), **common)
    raise ProviderConfigError(f"unknown provider: {kind!r} (use anthropic or openai-compatible)")
