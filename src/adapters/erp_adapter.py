"""ERPPort 实现：在 ERPClient 之上提供分页遍历、报表查询、缓存与探测能力。

只读：本适配器不存在任何写接口（采购 create/submit/place-order 本期不启用）。
"""
from __future__ import annotations

import time
from typing import Any, Iterator, Mapping, Sequence

from src.adapters.erp_client import ERPClient
from src.adapters.erp_contracts import MAX_LIMIT, ERPContract, get_contract, listable_contracts
from src.domain.errors import DomainError, ERPError, ERPValidationError
from src.domain.models import ERPPage


def _cache_key(kind: str, contract_key: str, params: Mapping[str, Any]) -> tuple[Any, ...]:
    return (kind, contract_key, tuple(sorted((str(k), str(v)) for k, v in params.items())))


class ERPAdapter:
    def __init__(self, client: ERPClient, *, cache: Any | None = None) -> None:
        self._client = client
        self._cache = cache

    # ------------------------------------------------------------ 基础信息
    def health(self) -> dict[str, Any]:
        return self._client.health()

    def me(self) -> dict[str, Any]:
        return self._client.me()

    # ------------------------------------------------------------ 列表分页
    def query(self, contract_key: str, params: Mapping[str, Any] | None = None) -> ERPPage:
        contract = get_contract(contract_key)
        clean = contract.validate_params(params)
        key = None
        if self._cache is not None:
            key = _cache_key("page", contract.key, clean)
            cached = self._cache.get(key)
            if isinstance(cached, ERPPage):
                return cached
        page = self._client.get_page(contract_key, clean)
        if self._cache is not None and key is not None:
            self._cache.set(key, page)
        return page

    def iter_items(
        self,
        contract_key: str,
        params: Mapping[str, Any] | None = None,
        *,
        page_size: int | None = None,
        max_pages: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        """按 offset/limit 翻页遍历；默认取契约上限（≤200），max_pages 防止误遍历百万级表。"""
        contract = get_contract(contract_key)
        if not contract.paginated:
            raise ERPValidationError(f"接口 {contract.key} 非分页接口，请使用 query_raw")
        base = contract.validate_params(params)
        if "limit" in base or "offset" in base:
            raise ERPValidationError(f"接口 {contract.key} 的 limit/offset 由分页遍历控制，请勿在 params 中传入")
        desired = min(MAX_LIMIT, contract.max_limit) if page_size is None else page_size
        size = contract.validate_params({"limit": desired})["limit"]
        fetched = 0
        page_no = 0
        while True:
            page = self.query(contract.key, {**base, "limit": size, "offset": fetched})
            if not page.items:
                break
            for item in page.items:
                yield item
            fetched += len(page.items)
            page_no += 1
            if page.total is not None and fetched >= page.total:
                break
            if page.total is None and len(page.items) < size:
                break
            if max_pages is not None and page_no >= max_pages:
                break

    # ------------------------------------------------------------ 聚合/报表
    def query_raw(self, contract_key: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        contract = get_contract(contract_key)
        clean = contract.validate_params(params)
        key = None
        if self._cache is not None:
            key = _cache_key("raw", contract.key, clean)
            cached = self._cache.get(key)
            if isinstance(cached, dict):
                return cached
        payload = self._client.get_raw(contract_key, clean)
        if self._cache is not None and key is not None:
            self._cache.set(key, payload)
        return payload

    # ------------------------------------------------------------ 缓存与诊断
    def invalidate_cache(self) -> None:
        if self._cache is not None:
            invalidate = getattr(self._cache, "invalidate", None)
            if callable(invalidate):
                invalidate()

    def probe_all(self) -> list[dict[str, Any]]:
        """对全部只读 GET 契约（25 个）做最小参数探测，返回逐接口结果。"""
        results: list[dict[str, Any]] = []
        for contract in listable_contracts():
            results.append(self.probe(contract))
        return results

    def probe(self, contract: ERPContract, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        smoke = dict(contract.smoke_params())
        if params is not None:
            smoke = dict(params)
        started = time.perf_counter()
        result: dict[str, Any] = {
            "index": contract.index,
            "key": contract.key,
            "name": contract.name,
            "category": contract.category,
            "method": contract.method,
            "path": contract.path,
            "params": smoke,
            "ok": False,
            "status": None,
            "elapsed_ms": None,
            "total": None,
            "items": None,
            "error": None,
        }
        try:
            payload = self._client.get_raw(contract.key, smoke)
            result["ok"] = True
            result["status"] = 200
            if isinstance(payload, dict):
                result["total"] = payload.get("total")
                if isinstance(payload.get("items"), list):
                    result["items"] = len(payload["items"])
        except ERPError as exc:
            result["status"] = exc.status
            result["error"] = f"[{type(exc).__name__}] {exc.message}"
        except DomainError as exc:
            result["error"] = f"[{type(exc).__name__}] {exc}"
        except Exception as exc:  # noqa: BLE001 - 探测需要保留原始失败原因
            result["error"] = f"[{type(exc).__name__}] {exc}"
        finally:
            result["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        return result

    def probe_sequence(self) -> Sequence[ERPContract]:
        return listable_contracts()
