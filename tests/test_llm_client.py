"""LLM 适配器与 FR-018 配置管理测试（离线，使用 FakeSession 不访问外网）。"""
import pytest

from src.adapters.llm_client import (
    AnthropicLLM,
    OpenAICompatibleLLM,
    build_llm,
)
from src.adapters.llm_stub import UnavailableLLM
from src.config import Settings, load_settings
from src.domain.errors import LLMError
from tests.fakes import FakeResponse, FakeSession


def test_openai_compatible_complete_request_and_parse():
    session = FakeSession([FakeResponse(200, {"choices": [{"message": {"content": "  你好，我是助手。 "}}]})])
    llm = OpenAICompatibleLLM(
        "secret-key", "https://api.deepseek.com/v1", "deepseek-chat", session=session
    )
    assert llm.is_available() is True
    reply = llm.complete("选品要注意什么？", system="你是选品助手")
    assert reply == "你好，我是助手。"
    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert call["headers"]["authorization"] == "Bearer secret-key"
    assert call["json"]["model"] == "deepseek-chat"
    assert call["json"]["messages"] == [
        {"role": "system", "content": "你是选品助手"},
        {"role": "user", "content": "选品要注意什么？"},
    ]


def test_anthropic_complete_url_headers_and_parse():
    session = FakeSession(
        [FakeResponse(200, {"content": [{"type": "text", "text": "Answer from Claude."}]})]
    )
    llm = AnthropicLLM("ant-key", "https://api.anthropic.com", "claude-3-5-sonnet-latest", session=session)
    reply = llm.complete("What to check?", system="Be factual.")
    assert reply == "Answer from Claude."
    call = session.calls[0]
    assert call["url"] == "https://api.anthropic.com/v1/messages"
    assert call["headers"]["x-api-key"] == "ant-key"
    assert call["headers"]["anthropic-version"] == "2023-06-01"
    assert call["json"]["system"] == "Be factual."
    assert call["json"]["messages"] == [{"role": "user", "content": "What to check?"}]


def test_anthropic_base_url_with_v1_suffix_not_duplicated():
    llm = AnthropicLLM("k", "https://proxy.test/anthropic/v1", "claude-x")
    assert llm._messages_url() == "https://proxy.test/anthropic/v1/messages"


@pytest.mark.parametrize(
    "response,message_part",
    [
        (FakeResponse(401, {"error": "unauthorized"}), "HTTP 401"),
        (FakeResponse(200, {"unexpected": True}), "结构"),
        (FakeResponse(200, {"choices": [{"message": {"content": "   "}}]}), "空内容"),
    ],
)
def test_llm_errors_raise_without_leaking_key(response, message_part):
    session = FakeSession([response])
    llm = OpenAICompatibleLLM("sk-super-secret", "https://api.openai.com/v1", "gpt-x", session=session)
    with pytest.raises(LLMError) as excinfo:
        llm.complete("hi")
    assert message_part in str(excinfo.value)
    assert "sk-super-secret" not in str(excinfo.value)


def test_llm_network_exception_wrapped():
    class BrokenSession:
        def request(self, *args, **kwargs):
            raise OSError("connection reset")

    llm = OpenAICompatibleLLM("sk-abc", "https://api.test/v1", "m", session=BrokenSession())
    with pytest.raises(LLMError) as excinfo:
        llm.complete("hi")
    assert "连接失败" in str(excinfo.value) or "connection reset" in str(excinfo.value)
    assert "sk-abc" not in str(excinfo.value)


def test_build_llm_provider_selection_and_unavailable():
    empty = build_llm(load_settings({}, load_dotenv_file=False))
    assert isinstance(empty, UnavailableLLM) and empty.is_available() is False
    with pytest.raises(Exception):
        empty.complete("x")

    openai = build_llm(
        load_settings(
            {"LLM_API_KEY": "k1", "LLM_BASE_URL": "https://api.siliconflow.cn/v1", "LLM_MODEL": "Qwen/Qwen2.5-7B"},
            load_dotenv_file=False,
        )
    )
    assert isinstance(openai, OpenAICompatibleLLM)

    anth = build_llm(
        load_settings({"ANTHROPIC_API_KEY": "k2", "LLM_PROVIDER": "anthropic"}, load_dotenv_file=False)
    )
    assert isinstance(anth, AnthropicLLM)

    inferred = build_llm(
        load_settings({"LLM_API_KEY": "k3", "LLM_MODEL": "claude-3-5-haiku"}, load_dotenv_file=False)
    )
    assert isinstance(inferred, AnthropicLLM)


def test_config_fr018_crawler_llm_defaults_and_summary():
    settings = load_settings(
        {
            "DEFAULT_SITE": "de",
            "DEFAULT_CURRENCY": "eur",
            "DEFAULT_TARGET_MARGIN_PCT": "30",
            "CRAWLER_TIMEOUT": "12",
            "CRAWLER_MAX_RETRIES": "2",
            "CRAWLER_DELAY": "0.5",
            "SELECTION_CACHE_TTL_SECONDS": "3600",
            "LLM_API_KEY": "K3y!",
            "LLM_PROVIDER": "openai",
        },
        load_dotenv_file=False,
    )
    assert settings.default_site == "DE" and settings.default_currency == "EUR"
    assert settings.default_target_margin_pct == "30"
    assert settings.crawler_timeout_seconds == 12.0
    assert settings.crawler_max_retries == 2 and settings.crawler_delay_seconds == 0.5
    assert settings.selection_cache_ttl_seconds == 3600
    assert settings.resolved_llm_provider == "openai" and settings.llm_credentials_ready() is True
    summary = settings.public_summary()
    assert summary["llm_configured"] is True and summary["llm_provider"] == "openai"
    assert "K3y!" not in str(summary)
    assert summary["crawler_timeout_seconds"] == 12.0 and summary["default_currency"] == "EUR"
    # Anthropic Key 不参与 repr/summary
    secret = Settings(anthropic_api_key="ANT-SECRET")
    assert "ANT-SECRET" not in repr(secret) and "ANT-SECRET" not in str(secret.public_summary())
