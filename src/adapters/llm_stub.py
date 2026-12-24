"""LLM 端口占位实现：未配置 Key 时明确拒绝并说明，不编造结果。Phase 3 选品接入真实调用。"""
from __future__ import annotations

from src.domain.errors import DataMissingError


class UnavailableLLM:
    def __init__(self, reason: str = "LLM 未配置：请设置 LLM_API_KEY（不配置时选品/解释走降级）") -> None:
        self._reason = reason

    def is_available(self) -> bool:
        return False

    def complete(self, prompt: str, *, system: str | None = None) -> str:
        raise DataMissingError(self._reason)
