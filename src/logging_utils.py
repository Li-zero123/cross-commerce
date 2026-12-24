"""日志与脱敏：Authorization、token、密码、API Key 一律不得出现在日志中。"""
from __future__ import annotations

import logging
import re
import sys
from typing import Iterable

_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}")
_AUTH_HEADER_RE = re.compile(r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?bearer\s+)[A-Za-z0-9._~+/=-]+")
_SECRET_KV_RE = re.compile(
    r"(?i)((?:appsecret|app_secret|password|access_token|refresh_token|api_key|apikey)['\"]?\s*[:=]\s*['\"]?)([^'\"\s,}&]+)"
)


def scrub(text: object, secrets: Iterable[str] = ()) -> str:
    """对文本做脱敏：先替换已知凭据原值，再按模式遮蔽 token/密码类字段。"""
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "***")
    out = _AUTH_HEADER_RE.sub(r"\1***", out)
    out = _BEARER_RE.sub(r"\1***", out)
    out = _SECRET_KV_RE.sub(r"\1***", out)
    return out


def configure_logging(level: int = logging.INFO) -> None:
    """幂等配置 crossr 日志命名空间，输出到 stderr。"""
    logger = logging.getLogger("crossr")
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
        logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def get_logger(name: str) -> logging.Logger:
    if name.startswith("crossr"):
        return logging.getLogger(name)
    return logging.getLogger(f"crossr.{name}")
