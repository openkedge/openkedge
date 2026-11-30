"""Minimal REST adapters for auditable external-model benchmark calls.

Only Python's standard library is used so request bodies and raw response bytes
remain explicit. API keys are read from environment variables and are never
returned in request metadata.
"""

from __future__ import annotations

import json
import os
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Tuple


RETRYABLE_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}


class EndpointError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        response_body: str = "",
        retryable: bool | None = None,
    ):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body
        self._retryable = retryable

    @property
    def retryable(self) -> bool:
        if self._retryable is not None:
            return self._retryable
        return self.status_code is None or self.status_code in RETRYABLE_STATUS_CODES


@dataclass(frozen=True)
class ProviderResult:
    request_body: dict
    raw_response: str
    response_json: dict
    response_headers: dict
    response_id: str | None
    returned_model: str | None
    output_text: str
    usage: dict
    finish_reason: str | None


def _selected_headers(headers: Mapping[str, str]) -> dict:
    wanted = {"request-id", "x-request-id", "x-goog-request-id", "cf-ray"}
    return {key.lower(): value for key, value in headers.items() if key.lower() in wanted}


def _post_json(url: str, headers: Mapping[str, str], body: Mapping[str, Any], timeout: float) -> Tuple[str, dict]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
            return raw, _selected_headers(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        raise EndpointError(
            f"provider returned HTTP {exc.code}",
            status_code=exc.code,
            response_body=raw,
        ) from exc
    except (urllib.error.URLError, TimeoutError, socket.timeout) as exc:
        raise EndpointError(f"provider request failed: {exc}") from exc


def _decode_object(raw_response: str) -> dict:
    try:
        response = json.loads(raw_response)
    except json.JSONDecodeError as exc:
        raise EndpointError(
            "provider returned non-JSON data",
            response_body=raw_response,
            retryable=False,
        ) from exc
    if not isinstance(response, dict):
        raise EndpointError(
            "provider returned a non-object JSON value",
            response_body=raw_response,
            retryable=False,
        )
    return response


def _api_key(spec: Mapping[str, Any]) -> str:
    variable = spec.get("api_key_env")
    if not isinstance(variable, str) or not variable:
        raise ValueError("each model must define a non-empty api_key_env")
    value = os.environ.get(variable)
    if not value:
        raise EndpointError(
            f"required API-key environment variable is unset: {variable}",
            retryable=False,
        )
    return value


def call_openai(
    spec: Mapping[str, Any], system_prompt: str, user_prompt: str, vote_schema: dict
) -> ProviderResult:
    model = str(spec["model"])
    base_url = str(spec.get("base_url", "https://api.openai.com/v1")).rstrip("/")
    body: Dict[str, Any] = {
        "model": model,
        "input": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "max_output_tokens": int(spec.get("max_output_tokens", 256)),
        "text": {
            "format": {
                "type": "json_schema",
                "name": "efd_reviewer_vote",
                "strict": True,
                "schema": vote_schema,
            }
        },
    }
    if spec.get("temperature") is not None:
        body["temperature"] = float(spec["temperature"])
    raw, headers = _post_json(
        f"{base_url}/responses",
        {"Authorization": f"Bearer {_api_key(spec)}"},
        body,
        float(spec.get("timeout_seconds", 120)),
    )
    response = _decode_object(raw)
    texts = []
    finish_reason = response.get("status")
    for item in response.get("output", []):
        if not isinstance(item, dict):
            continue
        for content in item.get("content", []):
            if isinstance(content, dict) and content.get("type") == "output_text":
                texts.append(content.get("text", ""))
            elif isinstance(content, dict) and content.get("type") == "refusal":
                raise EndpointError(
                    "provider refused the benchmark prompt",
                    response_body=raw,
                    retryable=False,
                )
    if not texts:
        raise EndpointError(
            "OpenAI response contained no output_text",
            response_body=raw,
            retryable=False,
        )
    return ProviderResult(
        request_body=body,
        raw_response=raw,
        response_json=response,
        response_headers=headers,
        response_id=response.get("id"),
        returned_model=response.get("model"),
        output_text="".join(texts),
        usage=response.get("usage", {}),
        finish_reason=str(finish_reason) if finish_reason is not None else None,
    )


def call_anthropic(
    spec: Mapping[str, Any], system_prompt: str, user_prompt: str, vote_schema: dict
) -> ProviderResult:
    model = str(spec["model"])
    base_url = str(spec.get("base_url", "https://api.anthropic.com/v1")).rstrip("/")
    body: Dict[str, Any] = {
        "model": model,
        "max_tokens": int(spec.get("max_output_tokens", 256)),
        "system": system_prompt,
        "messages": [{"role": "user", "content": user_prompt}],
        "output_config": {"format": {"type": "json_schema", "schema": vote_schema}},
    }
    if spec.get("temperature") is not None:
        body["temperature"] = float(spec["temperature"])
    raw, headers = _post_json(
        f"{base_url}/messages",
        {
            "x-api-key": _api_key(spec),
            "anthropic-version": str(spec.get("api_version", "2023-06-01")),
        },
        body,
        float(spec.get("timeout_seconds", 120)),
    )
    response = _decode_object(raw)
    texts = [
        block.get("text", "")
        for block in response.get("content", [])
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    if not texts:
        raise EndpointError(
            "Anthropic response contained no text block",
            response_body=raw,
            retryable=False,
        )
    return ProviderResult(
        request_body=body,
        raw_response=raw,
        response_json=response,
        response_headers=headers,
        response_id=response.get("id"),
        returned_model=response.get("model"),
        output_text="".join(texts),
        usage=response.get("usage", {}),
        finish_reason=response.get("stop_reason"),
    )


def call_google(
    spec: Mapping[str, Any], system_prompt: str, user_prompt: str, vote_schema: dict
) -> ProviderResult:
    model = str(spec["model"])
    encoded_model = urllib.parse.quote(model, safe="")
    base_url = str(
        spec.get("base_url", "https://generativelanguage.googleapis.com/v1beta")
    ).rstrip("/")
    generation_config: Dict[str, Any] = {
        "maxOutputTokens": int(spec.get("max_output_tokens", 256)),
        "responseMimeType": "application/json",
        "responseSchema": vote_schema,
    }
    if spec.get("temperature") is not None:
        generation_config["temperature"] = float(spec["temperature"])
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
        "generationConfig": generation_config,
    }
    raw, headers = _post_json(
        f"{base_url}/models/{encoded_model}:generateContent",
        {"x-goog-api-key": _api_key(spec)},
        body,
        float(spec.get("timeout_seconds", 120)),
    )
    response = _decode_object(raw)
    candidates = response.get("candidates", [])
    if not candidates or not isinstance(candidates[0], dict):
        raise EndpointError(
            "Google response contained no candidate",
            response_body=raw,
            retryable=False,
        )
    candidate = candidates[0]
    content = candidate.get("content", {})
    texts = [
        part.get("text", "")
        for part in content.get("parts", [])
        if isinstance(part, dict) and isinstance(part.get("text"), str)
    ]
    if not texts:
        raise EndpointError(
            "Google response contained no text part",
            response_body=raw,
            retryable=False,
        )
    return ProviderResult(
        request_body=body,
        raw_response=raw,
        response_json=response,
        response_headers=headers,
        response_id=headers.get("x-goog-request-id"),
        returned_model=model,
        output_text="".join(texts),
        usage=response.get("usageMetadata", {}),
        finish_reason=candidate.get("finishReason"),
    )


PROVIDERS = {
    "anthropic": call_anthropic,
    "google": call_google,
    "openai": call_openai,
}


def call_provider(
    spec: Mapping[str, Any], system_prompt: str, user_prompt: str, vote_schema: dict
) -> ProviderResult:
    provider = str(spec.get("provider", "")).lower()
    try:
        adapter = PROVIDERS[provider]
    except KeyError as exc:
        raise ValueError(f"unsupported provider {provider!r}; choose one of {sorted(PROVIDERS)}") from exc
    if not spec.get("model"):
        raise ValueError("each model must define a model ID")
    return adapter(spec, system_prompt, user_prompt, vote_schema)
