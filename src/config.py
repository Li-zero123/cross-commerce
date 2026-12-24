"""应用配置：全部通过环境变量加载；凭据不落盘、不写日志、不参与 repr。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

PROJECT_ROOT = Path(__file__).resolve().parents[1]
GOLDEN_DIR = PROJECT_ROOT / "data" / "golden"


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
    default_target_margin_pct: str = "25"
    llm_api_key: str = field(default="", repr=False)
    llm_base_url: str = ""
    llm_model: str = ""
    write_side_enabled: bool = False
    erp_budget_cny: str = "10000"
    erp_demo_as_of: str = "2026-03-31"
    erp_demo_sku: str = "TEE-RD-S"
    golden_dir: Path = GOLDEN_DIR

    def erp_credentials_ready(self) -> bool:
        return bool(self.erp_app_id and self.erp_app_secret)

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
            "default_target_margin_pct": self.default_target_margin_pct,
            "llm_configured": bool(self.llm_api_key),
            "llm_model": self.llm_model or "(未配置)",
            "write_side_enabled": self.write_side_enabled,
            "erp_budget_cny": self.erp_budget_cny,
            "erp_demo_as_of": self.erp_demo_as_of,
            "erp_demo_sku": self.erp_demo_sku,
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
        default_site=env.get("DEFAULT_SITE", "US"),
        default_target_margin_pct=env.get("DEFAULT_TARGET_MARGIN_PCT", "25"),
        llm_api_key=env.get("LLM_API_KEY", ""),
        llm_base_url=env.get("LLM_BASE_URL", ""),
        llm_model=env.get("LLM_MODEL", ""),
        write_side_enabled=_as_bool(env.get("ERP_WRITE_SIDE_ENABLED"), False),
        erp_budget_cny=env.get("ERP_BUDGET_CNY", "10000"),
        erp_demo_as_of=env.get("ERP_DEMO_AS_OF", "2026-03-31"),
        erp_demo_sku=env.get("ERP_DEMO_SKU", "TEE-RD-S"),
    )
