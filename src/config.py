"""应用配置：全部通过环境变量加载；凭据不落盘、不写日志、不参与 repr。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = PROJECT_ROOT / "data" / "golden"
STATE_DIR = PROJECT_ROOT / "data" / "state"
ACTIVITIES_FILE = PROJECT_ROOT / "data" / "activities" / "promotions.json"


def _load_dotenv(path: Path) -> None:
    """若存在 .env 且安装了 python-dotenv 则加载；不覆盖已有环境变量。"""
    if not path.exists():
        return
    try:
        from dotenv import load_dotenv
    except Exception:  # pragma: no cover - dotenv 可选
        return
    load_dotenv(path, override=False)


def _as_bool(value: str | None, default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: str | None, default: int) -> int:
    if value is None or not str(value).strip():
        return default
    try:
        return int(str(value).strip())
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    erp_base_url: str = "https://47.107.76.124/lingxing-erp"
    erp_app_id: str = ""
    erp_app_secret: str = field(default="", repr=False)
    erp_verify_ssl: bool = True
    erp_timeout_seconds: float = 30.0
    erp_max_retries: int = 2
    erp_backoff_seconds: float = 0.5
    erp_token_ttl_margin_seconds: int = 60
    erp_cache_ttl_seconds: int = 300
    selection_cache_ttl_seconds: int = 21600
    default_site: str = "US"
    default_currency: str = "USD"
    default_target_margin_pct: str = "25"
    llm_provider: str = ""  # "" = 自动（anthropic 关键字 → anthropic，否则 openai 兼容）
    llm_api_key: str = field(default="", repr=False)
    anthropic_api_key: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 30.0
    crawler_timeout_seconds: float = 30.0
    crawler_max_retries: int = 3
    crawler_delay_seconds: float = 1.0
    write_side_enabled: bool = False
    erp_budget_cny: str = "10000"
    erp_demo_as_of: str = "2026-03-31"
    erp_demo_sku: str = "TEE-RD-S"
    golden_dir: Path = GOLDEN_DIR
    state_dir: Path = STATE_DIR
    state_retention_max_items: int = 100  # 每类状态文件保留上限（0 = 不限制；超限归档）
    activities_file: Path = ACTIVITIES_FILE

    def erp_credentials_ready(self) -> bool:
        return bool(self.erp_app_id and self.erp_app_secret)

    @property
    def resolved_llm_provider(self) -> str:
        """解析 LLM 提供方：显式配置优先；否则按 base_url/model 关键字推断。"""
        provider = (self.llm_provider or "").strip().lower()
        if provider in {"openai", "anthropic"}:
            return provider
        probe = f"{self.llm_base_url} {self.llm_model}".lower()
        if "anthropic" in probe or "claude" in probe:
            return "anthropic"
        return "openai"

    def llm_credentials_ready(self) -> bool:
        if self.resolved_llm_provider == "anthropic":
            return bool(self.llm_api_key or self.anthropic_api_key)
        return bool(self.llm_api_key)

    def public_summary(self) -> dict[str, object]:
        """脱敏后的配置摘要，可安全用于 UI 与日志。"""
        return {
            "erp_base_url": self.erp_base_url,
            "erp_app_id": self.erp_app_id or "(未配置)",
            "erp_secret_configured": bool(self.erp_app_secret),
            "erp_verify_ssl": self.erp_verify_ssl,
            "erp_timeout_seconds": self.erp_timeout_seconds,
            "erp_max_retries": self.erp_max_retries,
            "erp_cache_ttl_seconds": self.erp_cache_ttl_seconds,
            "selection_cache_ttl_seconds": self.selection_cache_ttl_seconds,
            "default_site": self.default_site,
            "default_currency": self.default_currency,
            "default_target_margin_pct": self.default_target_margin_pct,
            "llm_configured": self.llm_credentials_ready(),
            "llm_provider": self.resolved_llm_provider,
            "llm_model": self.llm_model or "(未配置)",
            "llm_base_url": self.llm_base_url or "(默认)",
            "crawler_timeout_seconds": self.crawler_timeout_seconds,
            "crawler_max_retries": self.crawler_max_retries,
            "crawler_delay_seconds": self.crawler_delay_seconds,
            "write_side_enabled": self.write_side_enabled,
            "erp_budget_cny": self.erp_budget_cny,
            "erp_demo_as_of": self.erp_demo_as_of,
            "erp_demo_sku": self.erp_demo_sku,
            "state_dir": str(self.state_dir),
            "state_retention_max_items": self.state_retention_max_items,
            "activities_file": str(self.activities_file),
        }


def load_settings(
    environ: Mapping[str, str] | None = None, *, load_dotenv_file: bool = True
) -> Settings:
    """从给定映射或系统环境加载配置；测试可传字典避免污染。"""
    if environ is None:
        if load_dotenv_file:
            _load_dotenv(PROJECT_ROOT / ".env")
        env: Mapping[str, str] = os.environ
    else:
        env = environ
    return Settings(
        erp_base_url=env.get("ERP_BASE_URL", "https://47.107.76.124/lingxing-erp").rstrip("/"),
        erp_app_id=env.get("ERP_APP_ID", ""),
        erp_app_secret=env.get("ERP_APP_SECRET", ""),
        erp_verify_ssl=_as_bool(env.get("ERP_VERIFY_SSL"), True),
        erp_timeout_seconds=float(env.get("ERP_TIMEOUT_SECONDS", "30")),
        erp_max_retries=int(env.get("ERP_MAX_RETRIES", "2")),
        erp_backoff_seconds=float(env.get("ERP_BACKOFF_SECONDS", "0.5")),
        erp_token_ttl_margin_seconds=int(env.get("ERP_TOKEN_TTL_MARGIN_SECONDS", "60")),
        erp_cache_ttl_seconds=int(env.get("ERP_CACHE_TTL_SECONDS", "300")),
        selection_cache_ttl_seconds=int(env.get("SELECTION_CACHE_TTL_SECONDS", "21600")),
        default_site=(env.get("DEFAULT_SITE", "US") or "US").strip().upper(),
        default_currency=(env.get("DEFAULT_CURRENCY", "USD") or "USD").strip().upper(),
        default_target_margin_pct=env.get("DEFAULT_TARGET_MARGIN_PCT", "25"),
        llm_provider=(env.get("LLM_PROVIDER", "") or "").strip().lower(),
        llm_api_key=env.get("LLM_API_KEY", ""),
        anthropic_api_key=env.get("ANTHROPIC_API_KEY", ""),
        llm_base_url=env.get("LLM_BASE_URL", ""),
        llm_model=env.get("LLM_MODEL", ""),
        llm_timeout_seconds=float(env.get("LLM_TIMEOUT_SECONDS", "30")),
        crawler_timeout_seconds=float(env.get("CRAWLER_TIMEOUT", "30")),
        crawler_max_retries=int(env.get("CRAWLER_MAX_RETRIES", "3")),
        crawler_delay_seconds=float(env.get("CRAWLER_DELAY", "1.0")),
        write_side_enabled=_as_bool(env.get("ERP_WRITE_SIDE_ENABLED"), False),
        erp_budget_cny=env.get("ERP_BUDGET_CNY", "10000"),
        erp_demo_as_of=env.get("ERP_DEMO_AS_OF", "2026-03-31"),
        erp_demo_sku=env.get("ERP_DEMO_SKU", "TEE-RD-S"),
        state_dir=Path(env.get("APP_STATE_DIR") or STATE_DIR),
        state_retention_max_items=_as_int(env.get("STATE_RETENTION_MAX_ITEMS"), 100),
        activities_file=Path(env.get("APP_ACTIVITIES_FILE") or ACTIVITIES_FILE),
    )
