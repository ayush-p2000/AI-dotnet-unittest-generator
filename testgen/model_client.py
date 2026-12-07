"""
Custom AI Model Client Implementation
=====================================
OpenAI-compatible HTTP chat-completions client configured for internal / custom
endpoints (supporting self-signed SSL certificates with verify=False, Bearer auth,
and `content` / `reasoning` message extraction with explicit final-content retry).

This client is provider-agnostic: any OpenAI-compatible `/v1/chat/completions`
endpoint works (Qwen-coder, internal LLM gateways, local vLLM/TGI, etc.).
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


# Qwen3.5-122B-A10B hard model limits (262K context window, 65K max output)
QWEN_MAX_CONTEXT_WINDOW = 262144
QWEN_MAX_OUTPUT_TOKENS = 65536


def _estimate_tokens_conservative(text: str) -> int:
    """Conservative token estimate (~3.2 chars/token + overhead) so prompts stay safely under window limits."""
    return int(len(text) / 3.2) + 32 if text else 0


def get_token_budget(requested_output_tokens: Optional[int] = None) -> Dict[str, int]:
    """
    Computes the effective input + output token budget from `.env` controls,
    strictly clamped to Qwen3.5-122B-A10B's 262K context / 65K max-output limits:
    MODEL_CONTEXT_WINDOW, CONTEXT_LIMIT, MAX_CONTEXT_TOKENS,
    MODEL_HARD_MAX_OUTPUT_TOKENS, CUSTOM_MODEL_MAX_TOKENS, MAX_OUTPUT_TOKENS, MAX_TOKENS,
    MODEL_CONTEXT_SAFETY_TOKENS, and PROMPT_OVERFLOW_TOLERANCE_TOKENS.
    """
    model_max_ctx = parse_int_env(["MODEL_MAX_CONTEXT_CEILING"], QWEN_MAX_CONTEXT_WINDOW)
    model_max_out = parse_int_env(["MODEL_MAX_OUTPUT_CEILING"], QWEN_MAX_OUTPUT_TOKENS)

    window_candidates = [
        parse_int_env(["MODEL_CONTEXT_WINDOW"], 24000),
        parse_int_env(["CONTEXT_LIMIT", "MAX_CONTEXT_TOKENS"], 24000),
        model_max_ctx,
    ]
    context_window = min(window_candidates)

    global_out_ceilings = [
        parse_int_env(["MODEL_HARD_MAX_OUTPUT_TOKENS"], 9000),
        parse_int_env(["CUSTOM_MODEL_MAX_TOKENS"], 9000),
        parse_int_env(["MAX_OUTPUT_TOKENS", "MAX_TOKENS"], 9000),
        model_max_out,
    ]
    output_ceiling = min(global_out_ceilings)
    if requested_output_tokens is not None and requested_output_tokens > 0:
        max_output_tokens = min(requested_output_tokens, output_ceiling)
    else:
        max_output_tokens = output_ceiling

    safety_tokens = parse_int_env(["MODEL_CONTEXT_SAFETY_TOKENS"], 1000)
    tolerance_tokens = parse_int_env(["PROMPT_OVERFLOW_TOLERANCE_TOKENS"], 150)

    max_input_tokens = min(
        context_window - max_output_tokens,
        max(2048, context_window - max_output_tokens - safety_tokens + tolerance_tokens),
    )
    max_input_tokens = max(512, max_input_tokens)
    return {
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "safety_tokens": safety_tokens,
        "tolerance_tokens": tolerance_tokens,
        "max_input_tokens": max_input_tokens,
    }


class CustomModelClient:
    """
    HTTP client for custom OpenAI-compatible `/v1/chat/completions` endpoints.
    Works with any OpenAI-compatible provider (Qwen-coder, internal gateways,
    vLLM, TGI, LocalAI, etc.) using Bearer auth with configurable SSL verification
    and proxy bypass.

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
        # Provider is intentionally fixed to "custom"; the `provider` argument is
        # accepted for API compatibility but ignored — this client only speaks the
        # OpenAI-compatible chat-completions protocol.
        self.provider_name = "custom"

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
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            }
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
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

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
        Sends chat-completion prompt to the configured OpenAI-compatible endpoint
        and returns `ModelResponse`.

        Handles reasoning models that emit `reasoning` without `content` by
        issuing one explicit final-answer retry.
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

        budget = get_token_budget(requested_output_tokens=effective_max_tokens)
        est_input_tokens = _estimate_tokens_conservative(system_prompt) + _estimate_tokens_conservative(user_prompt)
        remaining_window = budget["context_window"] - est_input_tokens - 256
        if remaining_window < 512:
            # Emergency trim of oversized user_prompt to guarantee input + output never exceeds context_window (<=262K)
            max_allowed_user_chars = max(1000, int((budget["context_window"] - budget["max_output_tokens"] - 512) * 3.2) - len(system_prompt))
            if len(user_prompt) > max_allowed_user_chars:
                self.logger.warning(
                    "Prompt (~%d tokens) exceeded context window (%d); truncating user prompt to fit.",
                    est_input_tokens,
                    budget["context_window"],
                )
                user_prompt = user_prompt[:max_allowed_user_chars] + "\n// ... [Prompt trimmed to fit model context window]"
                request_payload["messages"][1]["content"] = user_prompt
                est_input_tokens = _estimate_tokens_conservative(system_prompt) + _estimate_tokens_conservative(user_prompt)
                remaining_window = budget["context_window"] - est_input_tokens - 256

        effective_max_tokens = min(budget["max_output_tokens"], max(512, remaining_window))
        request_payload["max_tokens"] = effective_max_tokens

        # Some gateways reject unknown parameters; only send thinking control
        # when we believe the endpoint supports it.
        if self.thinking_control == "off" and self._supports_thinking_kwargs is not False:
            request_payload["chat_template_kwargs"] = {"enable_thinking": False}

        request_json = json.dumps(request_payload)
        self.logger.debug("Sending prompt to endpoint %s (model=%s)", self.endpoint, target_model)

        start_time = time.time()
        status_code, response_body = self._post_json(request_json, timeout=effective_timeout)
        elapsed = time.time() - start_time

        # If server/proxy rejected optional chat_template_kwargs with 400/422,
        # remember and retry cleanly without it.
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

        try:
            completion = json.loads(response_body)
        except json.JSONDecodeError as e:
            self.logger.error(
                "Model API returned invalid JSON (%s), raw response: %s",
                status_code,
                response_body.replace("\\n", "").replace('\\"', '"')[:2000],
            )
            raise RuntimeError(f"Model API returned invalid JSON: {e}\n{response_body[:500]}")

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
            retry_est_in = est_input_tokens + _estimate_tokens_conservative(final_instruction)
            retry_rem = budget["context_window"] - retry_est_in - 256
            retry_payload["max_tokens"] = min(
                retry_payload.get("max_tokens") or budget["max_output_tokens"],
                parse_int_env(["MODEL_MAX_OUTPUT_CEILING"], QWEN_MAX_OUTPUT_TOKENS),
                max(512, retry_rem),
            )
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
            try:
                completion = json.loads(retry_body)
            except json.JSONDecodeError as e:
                self.logger.error(
                    "Model API returned invalid JSON during retry (%s), raw response: %s",
                    retry_status,
                    retry_body.replace("\\n", "").replace('\\"', '"')[:2000],
                )
                raise RuntimeError(
                    f"Model API returned invalid JSON during retry: {e}\n{retry_body[:500]}"
                )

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
