"""
Custom AI Model Client Implementation
=====================================
OpenAI-compatible HTTP chat-completions client configured for internal / custom
endpoints (supporting self-signed SSL certificates with verify=False, Bearer auth,
and `content` / `reasoning` message extraction with explicit final-content retry).
"""

import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv

from testgen.logger import get_logger

load_dotenv()

try:
    import requests
    import urllib3

    urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
    _HAS_REQUESTS = True
except ImportError:
    requests = None  # type: ignore[assignment]
    _HAS_REQUESTS = False


class ModelNotConfiguredError(NotImplementedError):
    """Raised when the custom model endpoint, API key, or model name is missing."""


class ModelRateLimitError(Exception):
    """Raised when the model backend returns HTTP 429 rate/quota exhaustion."""


@dataclass
class ModelResponse:
    """Normalized response returned by CustomModelClient.generate()."""
    content: str
    model: str
    finish_reason: Optional[str] = None
    usage: Optional[Dict[str, Optional[int]]] = None
    elapsed_sec: float = 0.0


def _parse_bool(raw: Optional[str], default: bool = False) -> bool:
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _parse_float(raw: Optional[str], default: float) -> float:
    if raw is None or raw == "":
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


# Public env helpers shared across testgen modules
def parse_bool_env(name: str, default: bool = False) -> bool:
    return _parse_bool(os.environ.get(name), default=default)


def parse_int_env(names: List[str], default: int) -> int:
    for name in names:
        raw = os.environ.get(name)
        if raw:
            try:
                val = int(raw.strip())
                if val > 0:
                    return val
            except ValueError:
                pass
    return default


def parse_float_env(names: List[str], default: float) -> float:
    for name in names:
        raw = os.environ.get(name)
        if raw:
            try:
                val = float(raw.strip())
                if val > 0:
                    return val
            except ValueError:
                pass
    return default


def get_token_budget(requested_output_tokens: Optional[int] = None) -> Dict[str, int]:
    """
    Computes the effective input + output token budget from `.env` controls:
    MODEL_CONTEXT_WINDOW, CONTEXT_LIMIT, MAX_CONTEXT_TOKENS,
    MODEL_HARD_MAX_OUTPUT_TOKENS, CUSTOM_MODEL_MAX_TOKENS, MAX_OUTPUT_TOKENS, MAX_TOKENS,
    MODEL_CONTEXT_SAFETY_TOKENS, and PROMPT_OVERFLOW_TOLERANCE_TOKENS.
    """
    window_candidates = [
        parse_int_env(["MODEL_CONTEXT_WINDOW"], 24000),
        parse_int_env(["CONTEXT_LIMIT", "MAX_CONTEXT_TOKENS"], 24000),
    ]
    context_window = min(window_candidates)

    global_out_ceilings = [
        parse_int_env(["MODEL_HARD_MAX_OUTPUT_TOKENS"], 9000),
        parse_int_env(["CUSTOM_MODEL_MAX_TOKENS"], 9000),
        parse_int_env(["MAX_OUTPUT_TOKENS", "MAX_TOKENS"], 9000),
    ]
    output_ceiling = min(global_out_ceilings)
    if requested_output_tokens is not None and requested_output_tokens > 0:
        max_output_tokens = min(requested_output_tokens, output_ceiling)
    else:
        max_output_tokens = output_ceiling

    safety_tokens = parse_int_env(["MODEL_CONTEXT_SAFETY_TOKENS"], 1000)
    tolerance_tokens = parse_int_env(["PROMPT_OVERFLOW_TOLERANCE_TOKENS"], 150)

    max_input_tokens = max(2048, context_window - max_output_tokens - safety_tokens + tolerance_tokens)
    return {
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "safety_tokens": safety_tokens,
        "tolerance_tokens": tolerance_tokens,
        "max_input_tokens": max_input_tokens,
    }


class CustomModelClient:
    """
    HTTP client for custom OpenAI-compatible `/v1/chat/completions` endpoints,
    plus an optional local `MODEL_PROVIDER=gemini` mode using the same token
    window and output budgets for local testing.
    Thread-safe via per-thread `requests.Session` (with stdlib `urllib` fallback).
    """

    provider_name: str = "custom"

    def __init__(
        self,
        model_name: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        verify_ssl: Optional[bool] = None,
        timeout: Optional[float] = None,
        use_proxy: Optional[bool] = None,
        provider: Optional[str] = None,
    ):
        self.logger = get_logger()
        resolved_provider = (
            provider
            or os.environ.get("MODEL_PROVIDER")
            or "custom"
        ).strip().lower()
        self.provider_name = "gemini" if resolved_provider == "gemini" else "custom"

        if self.provider_name == "gemini":
            self.model_name = (
                model_name
                or os.environ.get("GEMINI_MODEL")
                or "gemini-3.5-flash-lite"
            ).strip()
            raw_endpoint = (
                base_url
                or os.environ.get("GEMINI_BASE_URL")
                or "https://generativelanguage.googleapis.com/v1beta"
            ).strip()
            self.base_url = raw_endpoint
            self.endpoint = self._normalize_gemini_endpoint(raw_endpoint, self.model_name)
            self.api_key = (
                api_key
                or os.environ.get("GEMINI_API_KEY")
                or ""
            ).strip()
            self.verify_ssl = (
                verify_ssl
                if verify_ssl is not None
                else _parse_bool(os.environ.get("GEMINI_SSL_VERIFY"), default=True)
            )
            self.use_proxy = (
                use_proxy
                if use_proxy is not None
                else _parse_bool(os.environ.get("GEMINI_USE_PROXY"), default=True)
            )
        else:
            self.model_name = (
                model_name
                or os.environ.get("CUSTOM_MODEL_NAME")
                or os.environ.get("QwenModel")
                or "custom-model"
            ).strip()
            raw_endpoint = (
                base_url
                or os.environ.get("CUSTOM_MODEL_BASE_URL")
                or os.environ.get("CUSTOM_MODEL_URL")
                or os.environ.get("QwenEndpoint")
                or ""
            ).strip()
            self.base_url = raw_endpoint
            self.endpoint = self._normalize_endpoint(raw_endpoint)
            self.api_key = (
                api_key
                or os.environ.get("CUSTOM_MODEL_API_KEY")
                or os.environ.get("QwenApiKey")
                or ""
            ).strip()
            self.verify_ssl = (
                verify_ssl
                if verify_ssl is not None
                else _parse_bool(os.environ.get("CUSTOM_MODEL_SSL_VERIFY"), default=False)
            )
            self.use_proxy = (
                use_proxy
                if use_proxy is not None
                else _parse_bool(os.environ.get("CUSTOM_MODEL_USE_PROXY"), default=True)
            )

        self.default_timeout = (
            timeout
            if timeout is not None
            else _parse_float(os.environ.get("CUSTOM_MODEL_TIMEOUT"), default=900.0)
        )
        self.thinking_control = (
            os.environ.get("CUSTOM_MODEL_THINKING_CONTROL") or "auto"
        ).strip().lower()
        self._supports_thinking_kwargs: Optional[bool] = None
        self._thread_local = threading.local()

    @staticmethod
    def _normalize_gemini_endpoint(raw_url: str, model_name: str) -> str:
        cleaned = (raw_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        if cleaned.endswith(":generateContent"):
            return cleaned
        if "/models/" in cleaned:
            return f"{cleaned}:generateContent"
        return f"{cleaned}/models/{model_name}:generateContent"

    @staticmethod
    def _normalize_endpoint(raw_url: str) -> str:
        if not raw_url:
            return ""
        cleaned = raw_url.rstrip("/")
        if cleaned.endswith("/chat/completions"):
            return cleaned
        if cleaned.endswith("/v1"):
            return f"{cleaned}/chat/completions"
        return cleaned

    def is_configured(self) -> bool:
        """Returns True when endpoint URL, API key, and non-placeholder model name are set."""
        if not self.endpoint or not self.api_key or not self.model_name:
            return False
        if self.api_key.startswith("your_") or self.endpoint.startswith("your_"):
            return False
        return True

    def get_available_models(self) -> List[str]:
        """Returns model identifiers exposed to the CLI and Web UI."""
        return [self.model_name]

    def _get_session(self) -> Any:
        session = getattr(self._thread_local, "session", None)
        if session is None:
            session = requests.Session()
            session.trust_env = self.use_proxy
            headers = {"Content-Type": "application/json"}
            if self.provider_name == "gemini":
                headers["x-goog-api-key"] = self.api_key
            else:
                headers["Authorization"] = f"Bearer {self.api_key}"
            session.headers.update(headers)
            self._thread_local.session = session
        return session

    def _post_json(self, payload_json: str, timeout: float) -> tuple[int, str]:
        if _HAS_REQUESTS:
            session = self._get_session()
            resp = session.post(
                self.endpoint,
                data=payload_json,
                verify=self.verify_ssl,
                timeout=timeout,
            )
            return resp.status_code, resp.text

        # Stdlib fallback when `requests` is not installed
        headers = {"Content-Type": "application/json"}
        if self.provider_name == "gemini":
            headers["x-goog-api-key"] = self.api_key
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"

        req = urllib.request.Request(
            url=self.endpoint,
            data=payload_json.encode("utf-8"),
            headers=headers,
            method="POST",
        )
        handlers: List[Any] = []
        if not self.use_proxy:
            handlers.append(urllib.request.ProxyHandler({}))
        if not self.verify_ssl and self.endpoint.lower().startswith("https://"):
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            handlers.append(urllib.request.HTTPSHandler(context=ctx))

        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.status, resp.read().decode(charset, errors="replace")
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            return err.code, body

    def generate(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        model: Optional[str] = None,
        temperature: float = 0.1,
        max_tokens: Optional[int] = None,
        timeout: Optional[float] = None,
        response_contract: str = "complete_file",
    ) -> ModelResponse:
        """
        Sends chat-completion prompt to the configured endpoint and returns `ModelResponse`.
        """
        if not self.is_configured():
            raise ModelNotConfiguredError(
                "Custom AI model is not configured. Set CUSTOM_MODEL_BASE_URL, "
                "CUSTOM_MODEL_API_KEY, and CUSTOM_MODEL_NAME in .env."
            )

        target_model = (model or self.model_name).strip()
        effective_timeout = timeout if timeout is not None else self.default_timeout

        request_payload: Dict[str, Any] = {
            "model": target_model,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }

        effective_max_tokens = max_tokens

        env_max_tokens = os.environ.get("CUSTOM_MODEL_MAX_TOKENS")
        if env_max_tokens:
            try:
                parsed_max_tokens = int(env_max_tokens)
                if parsed_max_tokens > 0:
                    if effective_max_tokens is None:
                        effective_max_tokens = parsed_max_tokens
                    else:
                        effective_max_tokens = min(
                            effective_max_tokens,
                            parsed_max_tokens,
                        )
            except ValueError:
                self.logger.warning(
                    "Ignoring invalid CUSTOM_MODEL_MAX_TOKENS value: %s",
                    env_max_tokens,
                )

        hard_output_cap = os.environ.get("MODEL_HARD_MAX_OUTPUT_TOKENS")
        if hard_output_cap:
            try:
                parsed_hard_cap = int(hard_output_cap)
                if parsed_hard_cap > 0:
                    effective_max_tokens = min(
                        effective_max_tokens or parsed_hard_cap,
                        parsed_hard_cap,
                    )
            except ValueError:
                self.logger.warning(
                    "Ignoring invalid MODEL_HARD_MAX_OUTPUT_TOKENS value: %s",
                    hard_output_cap,
                )

        if effective_max_tokens is not None and effective_max_tokens > 0:
            request_payload["max_tokens"] = effective_max_tokens

        if self.provider_name != "gemini" and self.thinking_control == "off" and self._supports_thinking_kwargs is not False:
            request_payload["chat_template_kwargs"] = {"enable_thinking": False}

        if self.provider_name == "gemini":
            return self._generate_gemini(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                target_model=target_model,
                temperature=temperature,
                max_output_tokens=effective_max_tokens,
                timeout=effective_timeout,
            )

        request_json = json.dumps(request_payload)
        self.logger.debug("Sending prompt to endpoint %s (model=%s)", self.endpoint, target_model)

        start_time = time.time()
        status_code, response_body = self._post_json(request_json, timeout=effective_timeout)
        elapsed = time.time() - start_time

        # If server/proxy rejected optional chat_template_kwargs with 400/422, remember and retry cleanly
        if status_code in (400, 422) and "chat_template_kwargs" in request_payload:
            self.logger.info("Endpoint rejected `chat_template_kwargs` (%s); falling back to standard OpenAI payload.", status_code)
            self._supports_thinking_kwargs = False
            request_payload.pop("chat_template_kwargs", None)
            start_retry = time.time()
            status_code, response_body = self._post_json(json.dumps(request_payload), timeout=effective_timeout)
            elapsed += time.time() - start_retry
        elif "chat_template_kwargs" in request_payload and 200 <= status_code < 300:
            self._supports_thinking_kwargs = True

        self.logger.debug(
            "Raw model response (%s): %s",
            status_code,
            response_body.replace("\\n", "").replace('\\"', '"')[:2000],
        )

        if status_code == 429:
            self.logger.error("Model rate limited (HTTP 429): %s", response_body)
            raise ModelRateLimitError(f"Model API rate limit (429): {response_body}")

        if not (200 <= status_code < 300):
            self.logger.error(
                "Calling model got error (%s), raw response: %s",
                status_code,
                response_body.replace("\\n", "").replace('\\"', '"'),
            )
            raise RuntimeError(f"Model API Error: {status_code}\n{response_body}")

        completion = json.loads(response_body)
        choices = completion.get("choices") or [{}]
        first_choice = choices[0] if choices else {}
        message = first_choice.get("message") or {}
        content = message.get("content")
        reasoning = message.get("reasoning") or message.get("reasoning_content")

        should_retry_final = (
            (not content or not str(content).strip())
            and reasoning
            and str(reasoning).strip()
            and _parse_bool(
                os.environ.get("CUSTOM_MODEL_RETRY_FINAL_CONTENT"),
                default=True,
            )
        )

        if should_retry_final:
            self.logger.warning(
                "Model returned reasoning without final content. Retrying once "
                "with an explicit final-answer instruction; reasoning is not reused."
            )
            retry_payload = dict(request_payload)
            retry_payload["temperature"] = 0.0
            if hard_output_cap:
                try:
                    hc = int(hard_output_cap)
                    if hc > 0 and hc > (retry_payload.get("max_tokens") or 0):
                        retry_payload["max_tokens"] = hc
                except ValueError:
                    pass
            if self._supports_thinking_kwargs is not False and self.thinking_control in ("auto", "off"):
                retry_payload["chat_template_kwargs"] = {"enable_thinking": False}

            if response_contract == "method_patch":
                final_instruction = (
                    "/no_think\n"
                    "Return only the requested C# test-method replacement blocks and "
                    "deletion markers. Do not return a complete test file, analysis, or "
                    "text outside the required markers."
                )
            elif response_contract == "method_tests":
                final_instruction = (
                    "/no_think\n"
                    "Do NOT spend tokens thinking or writing analysis. "
                    "Start IMMEDIATELY with ```csharp and output ONLY 2-4 concise, valid xUnit "
                    "`[Fact]` / `[Theory]` test methods inside ONE ```csharp code block."
                )
            else:
                final_instruction = (
                    "/no_think\n"
                    "Do NOT spend tokens thinking or writing analysis. "
                    "Return the final answer now. Output exactly one complete C# test "
                    "file inside one ```csharp code block. Do not output analysis, "
                    "reasoning, explanations, alternatives, or text outside the code "
                    "block. Preserve source-grounded passing tests and apply every "
                    "compiler and runtime correction from the prompt."
                )
            retry_payload["messages"] = list(request_payload["messages"]) + [
                {
                    "role": "user",
                    "content": final_instruction,
                }
            ]
            retry_start = time.time()
            retry_status, retry_body = self._post_json(
                json.dumps(retry_payload),
                timeout=effective_timeout,
            )
            elapsed += time.time() - retry_start

            if retry_status in (400, 422) and "chat_template_kwargs" in retry_payload:
                self.logger.info("Endpoint rejected `chat_template_kwargs` during final-content retry (%s); retrying with `/no_think` standard OpenAI payload.", retry_status)
                self._supports_thinking_kwargs = False
                retry_payload.pop("chat_template_kwargs", None)
                retry_start2 = time.time()
                retry_status, retry_body = self._post_json(
                    json.dumps(retry_payload),
                    timeout=effective_timeout,
                )
                elapsed += time.time() - retry_start2
            elif "chat_template_kwargs" in retry_payload and 200 <= retry_status < 300:
                self._supports_thinking_kwargs = True

            if retry_status == 429:
                raise ModelRateLimitError(
                    f"Model API rate limit during final-content retry (429): {retry_body}"
                )
            if not (200 <= retry_status < 300):
                raise RuntimeError(
                    f"Model API Error during final-content retry: "
                    f"{retry_status}\n{retry_body}"
                )
            completion = json.loads(retry_body)
            choices = completion.get("choices") or [{}]
            first_choice = choices[0] if choices else {}
            message = first_choice.get("message") or {}
            content = message.get("content")
            reasoning = message.get("reasoning") or message.get("reasoning_content")

        if not content or not str(content).strip():
            if reasoning and str(reasoning).strip():
                raise RuntimeError(
                    "Model returned reasoning but no final content after one "
                    "final-answer retry. Reasoning cannot be used as generated code."
                )
            raise RuntimeError("No final content returned from model after retry.")

        usage_raw = completion.get("usage")
        usage_dict = None
        if isinstance(usage_raw, dict):
            usage_dict = {
                "prompt_tokens": usage_raw.get("prompt_tokens"),
                "completion_tokens": usage_raw.get("completion_tokens"),
                "total_tokens": usage_raw.get("total_tokens"),
            }

        return ModelResponse(
            content=str(content),
            model=completion.get("model") or target_model,
            finish_reason=first_choice.get("finish_reason"),
            usage=usage_dict,
            elapsed_sec=elapsed,
        )

    def _generate_gemini(
        self,
        system_prompt: str,
        user_prompt: str,
        target_model: str,
        temperature: float,
        max_output_tokens: Optional[int],
        timeout: float,
    ) -> ModelResponse:
        """Calls Gemini `generateContent` using the same context/output token ceilings."""
        gen_config: Dict[str, Any] = {"temperature": temperature}
        if max_output_tokens is not None and max_output_tokens > 0:
            gen_config["maxOutputTokens"] = max_output_tokens

        payload: Dict[str, Any] = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": gen_config,
        }
        self.logger.debug("Sending prompt to Gemini endpoint %s (model=%s)", self.endpoint, target_model)

        start_time = time.time()
        status_code, response_body = self._post_json(json.dumps(payload), timeout=timeout)
        elapsed = time.time() - start_time

        if status_code == 429:
            self.logger.error("Gemini rate limited (HTTP 429): %s", response_body)
            raise ModelRateLimitError(f"Gemini API rate limit (429): {response_body}")

        if not (200 <= status_code < 300):
            self.logger.error("Gemini API error (%s): %s", status_code, response_body[:2000])
            raise RuntimeError(f"Gemini API Error: {status_code}\n{response_body}")

        data = json.loads(response_body)
        candidates = data.get("candidates") or []
        first_cand = candidates[0] if candidates else {}
        parts = (first_cand.get("content") or {}).get("parts") or []
        text_chunks = [
            p.get("text", "")
            for p in parts
            if isinstance(p, dict) and p.get("text") and not p.get("thought")
        ]
        content = "\n".join(text_chunks).strip()
        if not content:
            raise RuntimeError(f"No content returned from Gemini: {response_body[:500]}")

        usage_raw = data.get("usageMetadata")
        usage_dict = None
        if isinstance(usage_raw, dict):
            usage_dict = {
                "prompt_tokens": usage_raw.get("promptTokenCount"),
                "completion_tokens": usage_raw.get("candidatesTokenCount"),
                "total_tokens": usage_raw.get("totalTokenCount"),
            }

        raw_finish = (first_cand.get("finishReason") or "").lower()
        finish_reason = "length" if "max_tokens" in raw_finish else (raw_finish or "stop")

        return ModelResponse(
            content=content,
            model=data.get("modelVersion") or target_model,
            finish_reason=finish_reason,
            usage=usage_dict,
            elapsed_sec=elapsed,
        )
