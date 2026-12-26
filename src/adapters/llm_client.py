"""LLM 适配器（FR-014 通用问答 / FR-018 配置管理）。

- OpenAI 兼容接口：DeepSeek、硅基流动等（POST {base_url}/chat/completions）；
- Anthropic Messages API（POST {base_url}/v1/messages，x-api-key + anthropic-version）；
- 未配置 Key 或调用失败时抛出 LLMError，由上层显式降级，不编造回答；
- 任何错误信息不回显 API Key。
"""
from __future__ import annotations

from typing import Any

from src.observability import timed
from src.config import Settings
from src.domain.errors import LLMError
from src.domain.ports import LLMPort  # noqa: F401 - 结构协议参考

DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_MODEL = "claude-3-5-sonnet-latest"
ANTHROPIC_VERSION = "2023-06-01"


def _error_text(response: Any, limit: int = 200) -> str:
    text = getattr(response, "text", "") or ""
    return str(text).replace("\n", " ")[:limit]


class _HTTPLLM:
    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_seconds: float = 30.0,
        session: Any | None = None,
        max_tokens: int = 1024,
    ) -> None:
        self._api_key = api_key or ""
        self._base_url = (base_url or "").rstrip("/")
        self._model = model or ""
        self._timeout = timeout_seconds
        self._session = session
        self._owns_session = session is None
        self._max_tokens = max_tokens

    def is_available(self) -> bool:
        return bool(self._api_key and self._base_url and self._model)

    def _post(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> Any:
        with timed("llm", self._model or type(self).__name__) as slot:
            if not self.is_available():
                raise LLMError("LLM 未配置：请设置 LLM_API_KEY / LLM_BASE_URL / LLM_MODEL")
            import httpx

            client = self._session
            if client is None:
                client = httpx.Client(timeout=self._timeout, follow_redirects=True)
                self._session = client
                self._owns_session = True
            try:
                resp = client.request(
                    "POST",
                    url,
                    json=payload,
                    headers={"content-type": "application/json", **headers},
                    timeout=self._timeout,
                )
            except Exception as exc:  # noqa: BLE001 - 网络异常统一封装为 LLMError（不含 Key）
                raise LLMError(f"LLM 请求失败：{type(exc).__name__}: {exc}") from exc
            code = getattr(resp, "status_code", None)
            if isinstance(code, int):
                slot["http_status"] = code
                if code >= 400:
                    slot["status"] = "error"
            return resp

    def close(self) -> None:
        if self._session is not None and self._owns_session:
            try:
                self._session.close()
            except Exception:  # noqa: BLE001 - 关闭失败不影响主流程
                pass
        self._session = None


class OpenAICompatibleLLM(_HTTPLLM):
    """OpenAI 兼容 Chat Completions（DeepSeek / 硅基流动 / OpenAI 等）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_OPENAI_BASE_URL,
        model: str = DEFAULT_OPENAI_MODEL,
        *,
        timeout_seconds: float = 30.0,
        session: Any | None = None,
        temperature: float = 0.2,
        max_tokens: int = 1024,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url or DEFAULT_OPENAI_BASE_URL,
            model=model or DEFAULT_OPENAI_MODEL,
            timeout_seconds=timeout_seconds,
            session=session,
            max_tokens=max_tokens,
        )
        self._temperature = temperature

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        messages: list[dict[str, str]] = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        url = f"{self._base_url}/chat/completions"
        response = self._post(
            url,
            {
                "model": self._model,
                "messages": messages,
                "temperature": self._temperature,
                "max_tokens": self._max_tokens,
            },
            {"authorization": f"Bearer {self._api_key}"},
        )
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            raise LLMError(f"LLM 返回 HTTP {status}：{_error_text(response)}", status=status)
        try:
            payload = response.json()
            content = payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LLMError("LLM 响应不是预期的 chat/completions 结构") from exc
        text = str(content or "").strip()
        if not text:
            raise LLMError("LLM 返回空内容")
        return text


class AnthropicLLM(_HTTPLLM):
    """Anthropic Messages API。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        *,
        timeout_seconds: float = 30.0,
        session: Any | None = None,
        max_tokens: int = 1024,
    ) -> None:
        super().__init__(
            api_key=api_key,
            base_url=base_url or DEFAULT_ANTHROPIC_BASE_URL,
            model=model or DEFAULT_ANTHROPIC_MODEL,
            timeout_seconds=timeout_seconds,
            session=session,
            max_tokens=max_tokens,
        )

    def _messages_url(self) -> str:
        if self._base_url.endswith("/v1"):
            return f"{self._base_url}/messages"
        return f"{self._base_url}/v1/messages"

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        payload: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            payload["system"] = system
        response = self._post(
            self._messages_url(),
            payload,
            {"x-api-key": self._api_key, "anthropic-version": ANTHROPIC_VERSION},
        )
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            raise LLMError(f"LLM 返回 HTTP {status}：{_error_text(response)}", status=status)
        try:
            body = response.json()
            blocks = body.get("content") or []
            parts = [str(b.get("text") or "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
            text = "\n".join(parts).strip()
        except (ValueError, AttributeError, TypeError) as exc:
            raise LLMError("LLM 响应不是预期的 Anthropic messages 结构") from exc
        if not text:
            raise LLMError("LLM 返回空内容")
        return text


def build_llm(settings: Settings, *, session: Any | None = None) -> LLMPort:
    """按配置构建 LLM；未配置 Key 时返回明确不可用的占位实现。"""
    from src.adapters.llm_stub import UnavailableLLM

    provider = settings.resolved_llm_provider
    if provider == "anthropic":
        api_key = settings.llm_api_key or settings.anthropic_api_key
        if not api_key:
            return UnavailableLLM("LLM 未配置：请设置 LLM_API_KEY 或 ANTHROPIC_API_KEY（未配置时问答走内置知识库降级）")
        return AnthropicLLM(
            api_key,
            settings.llm_base_url or DEFAULT_ANTHROPIC_BASE_URL,
            settings.llm_model or DEFAULT_ANTHROPIC_MODEL,
            timeout_seconds=settings.llm_timeout_seconds,
            session=session,
        )
    if not settings.llm_api_key:
        return UnavailableLLM("LLM 未配置：请设置 LLM_API_KEY（未配置时问答走内置知识库降级）")
    return OpenAICompatibleLLM(
        settings.llm_api_key,
        settings.llm_base_url or DEFAULT_OPENAI_BASE_URL,
        settings.llm_model or DEFAULT_OPENAI_MODEL,
        timeout_seconds=settings.llm_timeout_seconds,
        session=session,
    )
