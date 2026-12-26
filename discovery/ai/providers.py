from __future__ import annotations

import hashlib
import json
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import requests

from discovery.ai.config import (
    AIConfig,
    AIConfigurationError,
    AIProviderConfig,
)
from discovery.ai.contracts import AIRequest, AIResponse
from discovery.redaction import redact_text
from discovery.timeutils import to_utc, utc_now


class AIProviderError(RuntimeError):
    """Base provider error with safe, classified failure metadata."""

    error_kind = "provider_error"
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        retryable: bool | None = None,
        sanitized_message: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        response_hash: str | None = None,
        finish_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        if retryable is not None:
            self.retryable = retryable
        self.sanitized_message = sanitized_message or message
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.response_hash = response_hash
        self.finish_reason = finish_reason


class AIProviderConfigurationError(AIProviderError, AIConfigurationError):
    error_kind = "configuration"


class AIProviderDisabledError(AIProviderError):
    error_kind = "disabled"


class ProviderPreSendError(AIProviderError):
    """Failure proven to happen before the request could be sent."""

    error_kind = "pre_send"
    retryable = False


class ProviderKnownError(AIProviderError):
    """Provider returned a known non-inference failure (e.g. HTTP 4xx)."""

    error_kind = "failed"
    retryable = False


class ProviderRateLimitedError(AIProviderError):
    error_kind = "rate_limited"
    retryable = True


class ProviderUncertainError(AIProviderError):
    """Timeout/network/5xx after a request may have been sent/inferred."""

    error_kind = "uncertain"
    retryable = True


class ProviderMalformedResponseError(AIProviderError):
    """HTTP 200 response whose structured payload could not be parsed."""

    error_kind = "invalid_response"
    retryable = False


def compute_request_hash(request: AIRequest) -> str:
    payload = {
        "task": request.task,
        "system_prompt": request.system_prompt,
        "input_payload": request.input_payload,
        "response_schema": request.response_schema,
        "max_output_tokens": request.max_output_tokens,
        "temperature": request.temperature,
    }
    encoded = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_json_object(text: str) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty response text")
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start < 0 or end < start:
            raise ValueError("response is not valid JSON")
        try:
            parsed = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError as exc:
            raise ValueError("response is not valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("structured response must be a JSON object")
    return parsed


class AIProvider(ABC):
    """Common provider interface. No provider launches anything automatically."""

    provider_name = "unknown"
    requires_api_key = False

    @property
    @abstractmethod
    def model(self) -> str:
        raise NotImplementedError

    @abstractmethod
    def complete(self, request: AIRequest) -> AIResponse:
        raise NotImplementedError

    def readiness(self) -> dict[str, Any]:
        return {
            "provider": self.provider_name,
            "model": self.model,
            "ready": True,
            "issues": [],
        }

    def complete_once(self, request: AIRequest) -> AIResponse:
        """Single provider attempt without internal retry."""

        return self.complete(request)

    def complete_with_retries(
        self, request: AIRequest, *, max_retries: int | None = None
    ) -> AIResponse:
        """Standalone retry helper without budget accounting.

        Service execution uses ``execute_with_budget`` so every retry is a
        separate persistent ledger reservation/attempt instead.
        """

        retries = (
            int(max_retries)
            if max_retries is not None
            else int(getattr(self, "max_retries", 0))
        )
        last_error: AIProviderError | None = None
        for attempt in range(max(0, retries) + 1):
            try:
                return self.complete(request)
            except (ProviderRateLimitedError, ProviderUncertainError) as exc:
                last_error = exc
                if attempt >= retries:
                    raise
        if last_error is not None:
            raise last_error
        raise AIProviderError("provider failed without an error")


class DisabledProvider(AIProvider):
    provider_name = "disabled"
    requires_api_key = False

    @property
    def model(self) -> str:
        return "disabled"

    def complete(self, request: AIRequest) -> AIResponse:
        raise AIProviderDisabledError(
            "AI is disabled; deterministic Stage 6 analysis works without a provider."
        )

    def readiness(self) -> dict[str, Any]:
        return {
            "provider": "disabled",
            "model": "disabled",
            "ready": False,
            "issues": ["ai_disabled_deterministic_mode"],
            "mode": "deterministic",
        }

    def __repr__(self) -> str:
        return "DisabledProvider()"


class FakeProvider(AIProvider):
    """Deterministic no-network fake provider for tests and offline demos."""

    provider_name = "fake"
    requires_api_key = False

    def __init__(
        self,
        responses: Iterable[object] | None = None,
        *,
        provider: str = "fake",
        model: str = "fake-model",
        handler: Callable[[AIRequest], object] | None = None,
        clock: Callable[[], datetime] = utc_now,
        max_retries: int = 0,
    ) -> None:
        self.provider_name = provider
        self._model = model
        self._responses = list(responses or [])
        self._handler = handler
        self._clock = clock
        self.max_retries = int(max_retries)
        self.calls: list[AIRequest] = []

    @property
    def model(self) -> str:
        return self._model

    def queue(self, response: object) -> None:
        self._responses.append(response)

    def set_handler(self, handler: Callable[[AIRequest], object] | None) -> None:
        self._handler = handler

    def _next_response(self, request: AIRequest) -> object:
        if self._responses:
            return self._responses.pop(0)
        if self._handler is not None:
            return self._handler(request)
        return {}

    def _build_response(self, request: AIRequest, result: object) -> AIResponse:
        if isinstance(result, AIResponse):
            return result
        if isinstance(result, Exception):
            raise result
        if isinstance(result, dict):
            if "raise" in result and isinstance(result["raise"], BaseException):
                raise result["raise"]
            if "error_kind" in result or "error" in result:
                error_kind = str(result.get("error_kind") or "failed")
                message = str(result.get("error") or "fake provider error")
                status = result.get("http_status")
                if error_kind == "pre_send":
                    raise ProviderPreSendError(
                        message, http_status=status, sanitized_message=message
                    )
                if error_kind == "rate_limited":
                    raise ProviderRateLimitedError(
                        message, http_status=status or 429, sanitized_message=message
                    )
                if error_kind == "uncertain":
                    raise ProviderUncertainError(
                        message,
                        http_status=status,
                        sanitized_message=message,
                        input_tokens=result.get("input_tokens"),
                        output_tokens=result.get("output_tokens"),
                    )
                if error_kind == "invalid_response":
                    raise ProviderMalformedResponseError(
                        message,
                        http_status=status or 200,
                        sanitized_message=message,
                        input_tokens=result.get("input_tokens"),
                        output_tokens=result.get("output_tokens"),
                        response_hash=result.get("response_hash"),
                    )
                raise ProviderKnownError(
                    message, http_status=status, sanitized_message=message
                )
            if result.get("malformed") is True:
                raise ProviderMalformedResponseError(
                    str(result.get("error") or "malformed JSON response"),
                    http_status=result.get("http_status", 200),
                    sanitized_message="malformed JSON response",
                    input_tokens=result.get("input_tokens"),
                    output_tokens=result.get("output_tokens"),
                    response_hash=result.get("response_hash"),
                )
            if "parsed" in result and isinstance(result["parsed"], dict):
                parsed = result["parsed"]
                text = (
                    result.get("text")
                    if isinstance(result.get("text"), str)
                    else json.dumps(parsed, ensure_ascii=False, sort_keys=True)
                )
                input_tokens = result.get("input_tokens")
                output_tokens = result.get("output_tokens")
                finish_reason = result.get("finish_reason")
                usage_estimated = bool(result.get("usage_estimated", False))
            else:
                raw_text = result.get("text", "")
                if not isinstance(raw_text, str):
                    raise ProviderMalformedResponseError(
                        "response text is not a string",
                        http_status=result.get("http_status", 200),
                        sanitized_message="response text is not a string",
                        input_tokens=result.get("input_tokens"),
                        output_tokens=result.get("output_tokens"),
                    )
                try:
                    parsed = parse_json_object(raw_text)
                except ValueError as exc:
                    raise ProviderMalformedResponseError(
                        str(exc),
                        http_status=result.get("http_status", 200),
                        sanitized_message="malformed JSON response",
                        input_tokens=result.get("input_tokens"),
                        output_tokens=result.get("output_tokens"),
                        response_hash=hashlib.sha256(raw_text.encode("utf-8")).hexdigest(),
                    ) from exc
                text = raw_text
                input_tokens = result.get("input_tokens")
                output_tokens = result.get("output_tokens")
                finish_reason = result.get("finish_reason")
                usage_estimated = bool(result.get("usage_estimated", False))
            request_hash = compute_request_hash(request)
            response_hash = hashlib.sha256(
                (text + json.dumps(parsed, sort_keys=True, ensure_ascii=False, default=str)).encode(
                    "utf-8"
                )
            ).hexdigest()
            return AIResponse(
                provider=result.get("provider") or self.provider_name,
                model=result.get("model") or self._model,
                text=text,
                parsed=parsed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                usage_estimated=usage_estimated,
                latency_ms=result.get("latency_ms"),
                finish_reason=finish_reason,
                request_hash=request_hash,
                response_hash=response_hash,
                received_at=result.get("received_at") or self._clock(),
            )
        if isinstance(result, str):
            try:
                parsed = parse_json_object(result)
            except ValueError as exc:
                raise ProviderMalformedResponseError(
                    str(exc),
                    http_status=200,
                    sanitized_message="malformed JSON response",
                    response_hash=hashlib.sha256(result.encode("utf-8")).hexdigest(),
                ) from exc
            return AIResponse(
                provider=self.provider_name,
                model=self._model,
                text=result,
                parsed=parsed,
                request_hash=compute_request_hash(request),
                response_hash=hashlib.sha256(result.encode("utf-8")).hexdigest(),
                received_at=self._clock(),
            )
        raise ProviderMalformedResponseError(
            f"unsupported fake response type: {type(result).__name__}",
            http_status=200,
            sanitized_message="unsupported fake response type",
        )

    def complete(self, request: AIRequest) -> AIResponse:
        retries = max(0, int(getattr(self, "max_retries", 0)))
        for attempt in range(retries + 1):
            try:
                return self.complete_once(request)
            except (ProviderRateLimitedError, ProviderUncertainError):
                if attempt >= retries:
                    raise
        raise AIProviderError("fake provider failed without an error")

    def complete_once(self, request: AIRequest) -> AIResponse:
        self.calls.append(request.model_copy(deep=True))
        result = self._next_response(request)
        return self._build_response(request, result)

    def readiness(self) -> dict[str, Any]:
        return {
            "provider": self.provider_name,
            "model": self._model,
            "ready": True,
            "issues": [],
            "note": "Fake provider never performs network requests.",
        }

    def __repr__(self) -> str:
        return f"FakeProvider(provider={self.provider_name!r}, model={self._model!r})"


class OpenAICompatibleProvider(AIProvider):
    """OpenAI-compatible chat completions HTTP provider.

    Configurable base_url/model/timeout; API key is SecretStr and never logged,
    placed in repr, or included in request hashes. No endpoint/model is assumed
    beyond the configured base_url (with /chat/completions appended).
    """

    provider_name = "openai_compatible"
    requires_api_key = True

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: object | None = None,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 1024,
        temperature: float = 0.0,
        session: requests.Session | None = None,
        clock: Callable[[], datetime] = utc_now,
        provider_name: str | None = None,
        requires_api_key: bool | None = None,
    ) -> None:
        if not base_url or not str(base_url).strip():
            raise AIProviderConfigurationError("base_url is required")
        if not model or not str(model).strip():
            raise AIProviderConfigurationError("model is required")
        parsed_url = urlsplit(str(base_url).strip())
        if parsed_url.scheme.lower() not in {"http", "https"} or not parsed_url.netloc:
            raise AIProviderConfigurationError(
                "base_url must be a valid http:// or https:// URL"
            )
        if parsed_url.username is not None or parsed_url.password is not None:
            raise AIProviderConfigurationError(
                "base_url must not contain embedded credentials"
            )
        if parsed_url.query or parsed_url.fragment:
            raise AIProviderConfigurationError(
                "base_url must not contain query or fragment"
            )
        self.base_url = str(base_url).strip().rstrip("/")
        self._model = str(model).strip()
        if hasattr(api_key, "get_secret_value"):
            self._api_key: str | None = str(api_key.get_secret_value())  # type: ignore[union-attr]
        elif isinstance(api_key, str) and api_key.strip():
            self._api_key = api_key.strip()
        else:
            self._api_key = None
        if provider_name is not None:
            self.provider_name = provider_name
        if requires_api_key is not None:
            self.requires_api_key = requires_api_key
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = int(max_retries)
        self.max_output_tokens = int(max_output_tokens)
        self.temperature = float(temperature)
        self._session = session
        self._clock = clock
        if self.requires_api_key and not self._api_key:
            raise AIProviderConfigurationError(
                "API key is required for openai_compatible provider; "
                "configure it via environment variables."
            )

    @property
    def model(self) -> str:
        return self._model

    @property
    def endpoint(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    def __repr__(self) -> str:
        return (
            f"{type(self).__name__}(provider={self.provider_name!r}, "
            f"base_url={self.base_url!r}, model={self._model!r}, "
            f"api_key={'***' if self._api_key else None})"
        )

    def readiness(self) -> dict[str, Any]:
        issues: list[str] = []
        if self.requires_api_key and not self._api_key:
            issues.append("missing_api_key")
        if not self.base_url:
            issues.append("missing_base_url")
        if not self._model:
            issues.append("missing_model")
        return {
            "provider": self.provider_name,
            "model": self._model,
            "ready": not issues,
            "issues": issues,
            "base_url_configured": bool(self.base_url),
            "api_key_configured": bool(self._api_key),
            "network_probe": "not_performed",
        }

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _payload(self, request: AIRequest) -> dict[str, Any]:
        user_content = json.dumps(
            request.input_payload,
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
            default=str,
        )
        payload: dict[str, Any] = {
            "model": self._model,
            "messages": [
                {"role": "system", "content": request.system_prompt},
                {"role": "user", "content": user_content},
            ],
            "max_tokens": request.max_output_tokens,
            "temperature": request.temperature,
        }
        if request.response_schema is not None or request.task:
            payload["response_format"] = {"type": "json_object"}
        return payload

    def complete(self, request: AIRequest) -> AIResponse:
        retries = max(0, int(self.max_retries))
        last_error: AIProviderError | None = None
        for attempt in range(retries + 1):
            try:
                return self._complete_once(request)
            except (ProviderRateLimitedError, ProviderUncertainError) as exc:
                last_error = exc
                if attempt >= retries:
                    raise
        if last_error is not None:
            raise last_error
        raise AIProviderError("provider failed without an error")

    def complete_once(self, request: AIRequest) -> AIResponse:
        return self._complete_once(request)

    def _complete_once(self, request: AIRequest) -> AIResponse:
        request_hash = compute_request_hash(request)
        session = self._session or requests.Session()
        owns_session = self._session is None
        started = time.perf_counter()
        try:
            try:
                response = session.post(
                    self.endpoint,
                    headers=self._headers(),
                    json=self._payload(request),
                    timeout=self.timeout_seconds,
                )
            except (
                requests.exceptions.InvalidURL,
                requests.exceptions.MissingSchema,
                requests.exceptions.InvalidSchema,
            ) as exc:
                raise ProviderPreSendError(
                    "invalid provider URL configuration",
                    sanitized_message=redact_text(str(exc), self._api_key),
                ) from exc
            except requests.exceptions.RequestException as exc:
                raise ProviderUncertainError(
                    "provider request failed after possible send",
                    sanitized_message=redact_text(str(exc), self._api_key),
                ) from exc
            latency_ms = int((time.perf_counter() - started) * 1000)
            status = int(response.status_code)
            if status == 429:
                error_text = redact_text(getattr(response, "text", ""), self._api_key)[:500]
                raise ProviderRateLimitedError(
                    f"provider rate limited (HTTP 429): {error_text}",
                    http_status=status,
                    sanitized_message=error_text or "rate limited",
                )
            if 400 <= status < 500:
                error_text = redact_text(getattr(response, "text", ""), self._api_key)[:500]
                raise ProviderKnownError(
                    f"provider rejected request (HTTP {status}): {error_text}",
                    http_status=status,
                    sanitized_message=error_text or f"HTTP {status}",
                )
            if status >= 500:
                error_text = redact_text(getattr(response, "text", ""), self._api_key)[:500]
                raise ProviderUncertainError(
                    f"provider server error (HTTP {status}) after possible inference",
                    http_status=status,
                    sanitized_message=error_text or f"HTTP {status}",
                )
            if not 200 <= status < 300:
                error_text = redact_text(getattr(response, "text", ""), self._api_key)[:500]
                raise ProviderKnownError(
                    f"unexpected provider HTTP status {status}",
                    http_status=status,
                    sanitized_message=error_text or f"HTTP {status}",
                )
            try:
                body = response.json()
            except ValueError as exc:
                raw = getattr(response, "text", "")
                raise ProviderMalformedResponseError(
                    "provider response is not valid JSON",
                    http_status=status,
                    sanitized_message="provider response is not valid JSON",
                    response_hash=hashlib.sha256(
                        str(raw).encode("utf-8")
                    ).hexdigest(),
                ) from exc
            if not isinstance(body, dict):
                raise ProviderMalformedResponseError(
                    "provider JSON body must be an object",
                    http_status=status,
                    sanitized_message="provider JSON body must be an object",
                )
            usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
            input_tokens = usage.get("prompt_tokens", usage.get("input_tokens"))
            output_tokens = usage.get("completion_tokens", usage.get("output_tokens"))
            if isinstance(input_tokens, bool) or not isinstance(input_tokens, int):
                input_tokens = None
            if isinstance(output_tokens, bool) or not isinstance(output_tokens, int):
                output_tokens = None
            choices = body.get("choices")
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                raise ProviderMalformedResponseError(
                    "provider response has no choices",
                    http_status=status,
                    sanitized_message="provider response has no choices",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            choice = choices[0]
            message = choice.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if isinstance(content, list):
                content = "".join(
                    str(item.get("text", "")) if isinstance(item, dict) else str(item)
                    for item in content
                )
            if not isinstance(content, str):
                raise ProviderMalformedResponseError(
                    "provider response message content is missing",
                    http_status=status,
                    sanitized_message="provider response message content is missing",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                )
            finish_reason = (
                str(choice.get("finish_reason"))
                if choice.get("finish_reason") is not None
                else None
            )
            response_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            try:
                parsed = parse_json_object(content)
            except ValueError as exc:
                raise ProviderMalformedResponseError(
                    "provider structured output is malformed JSON",
                    http_status=status,
                    sanitized_message="provider structured output is malformed JSON",
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    response_hash=response_hash,
                    finish_reason=finish_reason,
                ) from exc
            return AIResponse(
                provider=self.provider_name,
                model=self._model,
                text=content,
                parsed=parsed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                usage_estimated=False,
                latency_ms=latency_ms,
                finish_reason=finish_reason,
                request_hash=request_hash,
                response_hash=response_hash,
                received_at=self._clock(),
            )
        finally:
            if owns_session:
                session.close()


class LocalProvider(OpenAICompatibleProvider):
    """Local OpenAI-compatible endpoint provider; never auto-started."""

    provider_name = "local"
    requires_api_key = False

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        max_output_tokens: int = 1024,
        temperature: float = 0.0,
        session: requests.Session | None = None,
        clock: Callable[[], datetime] = utc_now,
    ) -> None:
        super().__init__(
            base_url=base_url,
            model=model,
            api_key=None,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            session=session,
            clock=clock,
            provider_name="local",
            requires_api_key=False,
        )

    def __repr__(self) -> str:
        return (
            f"LocalProvider(base_url={self.base_url!r}, model={self._model!r})"
        )


def build_provider(config: AIConfig | AIProviderConfig) -> AIProvider:
    provider_config = config.provider_config if isinstance(config, AIConfig) else config
    provider = provider_config.provider
    if provider == "disabled":
        return DisabledProvider()
    if provider == "openai_compatible":
        if not provider_config.base_url or not provider_config.model:
            raise AIProviderConfigurationError(
                "base_url and model are required for openai_compatible provider"
            )
        try:
            provider_config.require_api_key()
        except AIConfigurationError as exc:
            raise AIProviderConfigurationError(str(exc)) from exc
        return OpenAICompatibleProvider(
            base_url=provider_config.base_url,
            model=provider_config.model,
            api_key=provider_config.api_key,
            timeout_seconds=provider_config.timeout_seconds,
            max_retries=provider_config.max_retries,
            max_output_tokens=provider_config.max_output_tokens,
            temperature=provider_config.temperature,
        )
    if provider == "local":
        if not provider_config.base_url or not provider_config.model:
            raise AIProviderConfigurationError(
                "base_url and model are required for local provider"
            )
        return LocalProvider(
            base_url=provider_config.base_url,
            model=provider_config.model,
            timeout_seconds=provider_config.timeout_seconds,
            max_retries=provider_config.max_retries,
            max_output_tokens=provider_config.max_output_tokens,
            temperature=provider_config.temperature,
        )
    raise AIProviderConfigurationError(f"unsupported provider: {provider}")


def provider_readiness(config: AIConfig | AIProviderConfig) -> dict[str, Any]:
    provider_config = config.provider_config if isinstance(config, AIConfig) else config
    if isinstance(config, AIConfig):
        mode = config.effective_mode
        enabled = config.enabled
        provider = config.effective_provider
    else:
        enabled = provider_config.provider != "disabled"
        provider = provider_config.provider
        mode = "deterministic" if provider == "disabled" else "hybrid"
    issues: list[str] = []
    if provider == "disabled":
        issues.append("ai_disabled_deterministic_mode")
        ready = False
    elif provider == "openai_compatible":
        if not provider_config.base_url:
            issues.append("missing_base_url")
        if not provider_config.model:
            issues.append("missing_model")
        if provider_config.api_key is None:
            issues.append("missing_api_key")
        ready = not issues
    elif provider == "local":
        if not provider_config.base_url:
            issues.append("missing_base_url")
        if not provider_config.model:
            issues.append("missing_model")
        ready = not issues
    else:
        issues.append("unsupported_provider")
        ready = False
    return {
        "provider": provider,
        "enabled": enabled,
        "mode": mode,
        "ready": ready,
        "model": provider_config.model,
        "base_url_configured": bool(provider_config.base_url),
        "api_key_configured": provider_config.api_key is not None,
        "network_probe": "not_performed",
        "issues": issues,
    }
