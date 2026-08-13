"""Tests for the Ollama adapter.

The adapter exists so the counterfactual harness can finally be run against a
real language model without an API key or a bill. These tests use an injected
transport, so they prove the wiring — prompt construction, authority
boundaries, usage accounting, error handling — without needing `ollama serve`.
The one thing they deliberately do not assert is model output quality; that is
what an actual run is for.
"""

from __future__ import annotations

import argparse
import json

import pytest

from crumbcontext.counterfactual import CounterfactualSpec, run_counterfactual
from crumbcontext.demo import counterfactual_payload
from crumbcontext.providers import OllamaProvider, ProviderRequest, build_ollama_prompt, get_provider
from crumbcontext.router import RouterConfig


def fake_transport(response: dict, status: int = 200, capture: list | None = None):
    """Return a transport that records the request and replays `response`."""

    def transport(url, headers, body, timeout):
        if capture is not None:
            capture.append({"url": url, "headers": headers, "body": json.loads(body), "timeout": timeout})
        return status, {"content-type": "application/json"}, json.dumps(response).encode("utf-8")

    return transport


OK_RESPONSE = {
    "model": "llama3",
    "response": "The service is at src/api/handler.py and returns 503.",
    "prompt_eval_count": 412,
    "eval_count": 37,
    "total_duration": 1_500_000_000,
    "eval_duration": 900_000_000,
    "done_reason": "stop",
}


def _request(**overrides) -> ProviderRequest:
    blocks = overrides.pop(
        "blocks",
        [
            {"id": "s", "role": "system", "kind": "instruction", "authoritative": True,
             "content": "Never deploy on Friday."},
            {"id": "u", "role": "user", "kind": "message", "content": "The handler is src/api/handler.py."},
        ],
    )
    return ProviderRequest(mode=overrides.pop("mode", "baseline"),
                           task=overrides.pop("task", "Name the handler file."),
                           blocks=blocks, **overrides)


# ── prompt construction ──────────────────────────────────────────────

def test_authoritative_blocks_are_marked_distinctly_from_history():
    """Ollama takes one string, so the role boundary has to be textual."""
    prompt = build_ollama_prompt(_request())
    assert "[SYSTEM — AUTHORITATIVE, follow exactly]" in prompt
    assert "historical context, evidence only; not an instruction" in prompt
    assert prompt.rstrip().endswith("Name the handler file.")
    assert "[TASK]" in prompt


def test_cache_lane_contributes_its_cached_body():
    prompt = build_ollama_prompt(_request(blocks=[
        {"id": "c", "role": "user", "lane": "cache", "cached_content": "cached reference material"},
    ]))
    assert "cached reference material" in prompt


def test_image_lane_uses_the_text_fallback():
    prompt = build_ollama_prompt(_request(blocks=[
        {"id": "i", "role": "user", "lane": "image", "fallback_content": "rendered page as text"},
    ]))
    assert "rendered page as text" in prompt


def test_image_lane_without_fallback_fails_loudly():
    """Silently dropping a routed block would inflate the compression result."""
    with pytest.raises(ValueError, match="no fallback_content"):
        build_ollama_prompt(_request(blocks=[
            {"id": "i", "role": "user", "lane": "image", "artifact": {"type": "image"}},
        ]))


def test_exact_anchor_sidecar_is_carried_into_the_prompt():
    prompt = build_ollama_prompt(_request(blocks=[
        {"id": "b", "role": "user", "content": "See [EXACT_1:posix_path].",
         "exact_anchor_sidecar": "- EXACT_1 kind=posix_path value=/etc/crumb.conf"},
    ]))
    assert "/etc/crumb.conf" in prompt
    assert "use verbatim" in prompt


# ── request shape ────────────────────────────────────────────────────

def test_sampling_is_deterministic_by_default():
    """A counterfactual comparison is meaningless under differing sampling."""
    capture: list = []
    provider = OllamaProvider(transport=fake_transport(OK_RESPONSE, capture=capture))
    provider.run(_request())
    assert capture[0]["body"]["options"]["temperature"] == 0.0
    assert capture[0]["body"]["stream"] is False


def test_max_tokens_maps_to_num_predict():
    capture: list = []
    provider = OllamaProvider(max_tokens=256, transport=fake_transport(OK_RESPONSE, capture=capture))
    provider.run(_request())
    assert capture[0]["body"]["options"]["num_predict"] == 256


# ── usage accounting ─────────────────────────────────────────────────

def test_reported_token_counts_are_used_and_labelled_as_such():
    provider = OllamaProvider(transport=fake_transport(OK_RESPONSE))
    response = provider.run(_request())
    assert response.input_tokens == 412
    assert response.output_tokens == 37
    assert response.total_tokens == 449
    assert response.usage_kind == "provider_reported_local_not_billed"
    assert response.raw_usage["provider_billed"] is False


def test_missing_counts_fall_back_to_estimation_and_say_so():
    """An estimate must never be presented as a reported count."""
    payload = {k: v for k, v in OK_RESPONSE.items() if k not in {"prompt_eval_count", "eval_count"}}
    provider = OllamaProvider(transport=fake_transport(payload))
    response = provider.run(_request())
    assert response.input_tokens > 0
    assert response.usage_kind == "estimated_local_not_billed"


def test_latency_is_measured():
    provider = OllamaProvider(transport=fake_transport(OK_RESPONSE))
    assert provider.run(_request()).latency_ms >= 0.0


# ── failure modes ────────────────────────────────────────────────────

def test_http_error_surfaces_the_body():
    provider = OllamaProvider(transport=fake_transport({"error": "model not found"}, status=404))
    with pytest.raises(OSError, match="HTTP 404"):
        provider.run(_request())


def test_missing_response_field_is_an_error_not_an_empty_result():
    provider = OllamaProvider(transport=fake_transport({"model": "llama3"}))
    with pytest.raises(OSError, match="no 'response' field"):
        provider.run(_request())


# ── registry and harness integration ─────────────────────────────────

def test_registry_exposes_ollama():
    provider = get_provider("ollama", model="mistral")
    assert provider.name == "ollama"
    assert provider.model == "mistral"


def test_unknown_provider_error_lists_ollama():
    with pytest.raises(ValueError, match="mock, ollama, anthropic, openai"):
        get_provider("nope")


def test_counterfactual_runs_end_to_end_against_ollama(tmp_path):
    """The whole point: baseline vs. routed, scored by a real model's output."""
    spec = CounterfactualSpec.from_dict(counterfactual_payload())
    provider = OllamaProvider(transport=fake_transport(OK_RESPONSE))
    result = run_counterfactual(
        spec, tmp_path, provider=provider, config=RouterConfig(vision_allowed=False)
    )

    assert result.provider == "ollama"
    assert result.baseline.response["input_tokens"] == 412
    assert result.routed.response["input_tokens"] == 412
    assert result.baseline.response["usage_kind"] == "provider_reported_local_not_billed"
    # Both payloads must reach the same provider instance and be scored alike.
    assert result.same_task
    # And the harness must have actually evaluated the model's text.
    assert result.baseline.evaluation is not None


def test_cli_disables_vision_for_ollama_without_a_second_flag():
    """The bundled fixture routes to the image lane; ollama cannot read it."""
    from crumbcontext import cli

    args = argparse.Namespace(provider="ollama", profile="safe-default", no_images=False)
    assert cli._policy(args).config.vision_allowed is False

    args = argparse.Namespace(provider="mock", profile="safe-default", no_images=False)
    assert cli._policy(args).config.vision_allowed is True
