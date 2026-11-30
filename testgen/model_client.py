"""
Custom AI Model Client Implementation
=====================================
OpenAI-compatible HTTP chat-completions client configured for internal / custom
endpoints (supporting self-signed SSL certificates with verify=False, Bearer auth,
and `content` / `reasoning` message extraction).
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


class CustomModelClient:
    """
    HTTP client for custom OpenAI-compatible `/v1/chat/completions` endpoints.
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
    ):
        self.logger = get_logger()
        self.model_name = (
            model_name
            or os.environ.get("CUSTOM_MODEL_NAME")
            or os.environ.get("QwenModel")
            or "custom-model"
        ).strip()
        raw_endpoint = (
            base_url
            or os.environ.get("CUSTOM_MODEL_BASE_URL")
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
            session.headers.update({
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            })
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
        req = urllib.request.Request(
            url=self.endpoint,
            data=payload_json.encode("utf-8"),
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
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

        env_max_tokens = os.environ.get("CUSTOM_MODEL_MAX_TOKENS")
        if max_tokens is not None and env_max_tokens:
            try:
                mt = int(env_max_tokens)
                if mt > 0:
                    request_payload["max_tokens"] = mt
            except ValueError:
                pass

        request_json = json.dumps(request_payload)
        self.logger.debug("Sending prompt to endpoint %s (model=%s)", self.endpoint, target_model)

        start_time = time.time()
        status_code, response_body = self._post_json(request_json, timeout=effective_timeout)
        elapsed = time.time() - start_time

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
        content = message.get("content") or message.get("reasoning")

        if not content or not str(content).strip():
            raise RuntimeError("No content returned from model.")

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
