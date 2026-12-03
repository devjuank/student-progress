"""Providers, including an OpenAI-compatible server over real HTTP (a fake: it says nothing about quality)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from harness import runner
from reviewer.providers import LiteLLMProvider, ProviderConfigError, build_provider

SELF_HOSTED = {"provider": "openai-compatible", "model_env": "SELF_HOSTED_MODEL", "base_url_env": "SELF_HOSTED_BASE_URL",
               "api_key_env": "SELF_HOSTED_API_KEY", "max_tokens": 123,
               "pricing": {"input_per_mtok": 1.0, "output_per_mtok": 2.0}}


def response(model="claude-x-2026"):
    return SimpleNamespace(model=model, choices=[SimpleNamespace(message=SimpleNamespace(content="hi"))],
                           usage=SimpleNamespace(prompt_tokens=1_000_000, completion_tokens=500_000))


@pytest.fixture
def server(monkeypatch):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, self.headers["Authorization"], body))
            payload = json.dumps({
                "id": "1", "object": "chat.completion", "created": 1, "model": "local-model-q4",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": '{"findings": []}'}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("SELF_HOSTED_MODEL", "local-model")
    monkeypatch.setenv("SELF_HOSTED_BASE_URL", f"http://127.0.0.1:{httpd.server_port}/v1")
    monkeypatch.setenv("SELF_HOSTED_API_KEY", "unused")
    yield requests
    httpd.shutdown()


def test_openai_compatible_provider_over_http(server):
    provider = build_provider(SELF_HOSTED)
    generation = provider.generate([{"role": "user", "content": "hello"}])
    path, auth, body = server[0]
    assert path == "/v1/chat/completions" and auth == "Bearer unused"
    assert body["model"] == "local-model" and "temperature" not in body
    assert generation.text == '{"findings": []}'
    assert (generation.input_tokens, generation.output_tokens) == (1000, 500)
    assert generation.cost_usd == pytest.approx(0.002) and generation.latency_s > 0
    assert (provider.provider_name(), provider.model_name()) == ("openai-compatible", "openai/local-model")
    assert provider.model_version() == "local-model-q4"


def test_anthropic_provider_sends_only_supported_parameters(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    calls = []
    provider = build_provider({"provider": "anthropic", "model": "claude-x"},
                              completion=lambda **kw: calls.append(kw) or response())
    provider.generate([])
    assert set(calls[0]) == {"model", "messages", "max_tokens"} and calls[0]["model"] == "anthropic/claude-x"
    assert provider.provider_name() == "anthropic" and provider.model_version() == "claude-x-2026"


def test_unknown_price_is_none_not_zero():
    provider = LiteLLMProvider("acme/unpriced", completion=lambda **_: response("unpriced"))
    assert provider.generate([]).cost_usd is None


@pytest.mark.parametrize("config", [
    {"provider": "anthropic", "model": "claude-x"},
    SELF_HOSTED,
    {"provider": "magic", "model": "m"},
    {"provider": "anthropic"},
])
def test_incomplete_configuration_fails_before_calling(monkeypatch, config):
    for name in ("ANTHROPIC_API_KEY", "SELF_HOSTED_MODEL", "SELF_HOSTED_BASE_URL", "SELF_HOSTED_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ProviderConfigError):
        build_provider(config)


def test_models_file_is_valid_and_production_matches_the_gate_default(monkeypatch):
    from reviewer.llm import DEFAULT_MODEL

    monkeypatch.setenv("ANTHROPIC_API_KEY", "x")
    production = runner.make_providers([runner.load_production_key()])
    assert [p.model_name() for p in production.values()] == [DEFAULT_MODEL]
    with pytest.raises(ProviderConfigError, match="unknown models"):
        runner.make_providers(["nope"])
