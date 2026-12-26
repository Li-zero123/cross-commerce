"""ERP HTTP 客户端：token 获取/刷新、Bearer 注入、白名单校验、分页、重试与错误封套解析。

凭据（appId/appSecret）只保存在内存属性中，不写日志、不出现在 repr/异常消息。
能力：只读 GET（27 个契约）+ 认证 POST + 采购单写 POST（写侧默认不启用，由
`ERP_WRITE_SIDE_ENABLED` 开关与调用方幂等控制；POST 不自动重试，避免重复建单）。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Mapping

import requests
import urllib3
from urllib3.exceptions import InsecureRequestWarning

from src.observability import timed
from src.adapters.erp_contracts import ERPContract, get_contract
from src.domain.errors import (
    ERPAuthError,
    ERPError,
    ERPNotFoundError,
    ERPParseError,
    ERPScopeError,
    ERPTransportError,
    ERPValidationError,
)
from src.domain.models import ERPPage
from src.logging_utils import get_logger

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_AUTH_CONTRACT_PATH = "/api/auth-server/oauth/access-token"


class ERPClient:
    def __init__(
        self,
        *,
        base_url: str,
        app_id: str = "",
        app_secret: str = "",
        verify_ssl: bool = True,
        timeout_seconds: float = 30.0,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        token_ttl_margin_seconds: int = 60,
        session: Any | None = None,
        sleep_fn: Any = time.sleep,
        time_fn: Any = time.monotonic,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._app_id = app_id
        self._app_secret = app_secret
        self._verify_ssl = bool(verify_ssl)
        self._timeout = float(timeout_seconds)
        self._max_retries = max(0, int(max_retries))
        self._backoff = float(backoff_seconds)
        self._ttl_margin = max(0, int(token_ttl_margin_seconds))
        self._session = session if session is not None else requests.Session()
        self._sleep = sleep_fn
        self._time = time_fn
        self._lock = threading.Lock()
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._logger = get_logger("adapters.erp_client")
        if not self._verify_ssl:
            urllib3.disable_warnings(InsecureRequestWarning)

    # ------------------------------------------------------------------ 认证
    def invalidate_token(self) -> None:
        with self._lock:
            self._token = None
            self._token_expires_at = 0.0

    def authenticate(self) -> str:
        """强制获取新 token（缓存刷新）。凭据缺失或返回异常时抛 ERPAuthError。"""
        with self._lock:
            return self._fetch_token_locked()

    def _ensure_token(self) -> str:
        with self._lock:
            if self._token and self._time() < self._token_expires_at:
                return self._token
            return self._fetch_token_locked()

    def _fetch_token_locked(self) -> str:
        if not self._app_id or not self._app_secret:
            raise ERPAuthError("ERP 凭据未配置：请设置环境变量 ERP_APP_ID / ERP_APP_SECRET")
        url = f"{self._base_url}{_AUTH_CONTRACT_PATH}"
        resp = self._send("POST", url, json_body={"appId": self._app_id, "appSecret": self._app_secret})
        payload = self._parse_json(resp, _AUTH_CONTRACT_PATH)
        if resp.status_code != 200:
            self._raise_http_error(resp.status_code, payload, _AUTH_CONTRACT_PATH)
        if not isinstance(payload, dict):
            raise ERPAuthError("认证响应不是 JSON 对象", path=_AUTH_CONTRACT_PATH)
        if payload.get("code") not in (0, None):
            raise ERPAuthError(
                f"认证失败：{payload.get('message') or '未知错误'}",
                code=payload.get("code"),
                status=resp.status_code,
                path=_AUTH_CONTRACT_PATH,
            )
        data = payload.get("data") or {}
        token = data.get("access_token")
        if not isinstance(token, str) or not token:
            raise ERPAuthError("认证响应缺少 access_token", path=_AUTH_CONTRACT_PATH)
        expires_in = int(data.get("expires_in") or 7200)
        self._token = token
        self._token_expires_at = self._time() + max(0, expires_in - self._ttl_margin)
        self._logger.info("ERP token 已刷新，expires_in=%ss", expires_in)
        return token

    # ------------------------------------------------------------------ 只读查询
    def get_raw(self, contract_key: str, params: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """调用只读 GET 接口并返回完整 JSON 对象；参数不在白名单/分页越界时本地直接拒绝。"""
        with timed("erp", contract_key) as slot:
            try:
                contract = get_contract(contract_key)
                if contract.method != "GET":
                    raise ERPValidationError(f"接口 {contract.key} 为 {contract.method}，不能通过 get_raw 调用")
                clean = contract.validate_params(params)
                return self._authorized_get(contract, clean)
            except Exception:
                slot["status"] = "error"
                raise

    def get_page(self, contract_key: str, params: Mapping[str, Any] | None = None) -> ERPPage:
        """调用列表分页接口，解析统一分页信封为 ERPPage。"""
        contract = get_contract(contract_key)
        payload = self.get_raw(contract_key, params)
        items = payload.get("items")
        if not isinstance(items, list):
            raise ERPParseError(
                f"接口 {contract.key} 响应不含 items 列表（聚合接口请使用 get_raw）", path=contract.path
            )
        meta = {k: v for k, v in payload.items() if k not in {"items", "total", "limit", "offset"}}
        total = payload.get("total")
        return ERPPage(
            contract_key=contract.key,
            items=items,
            total=int(total) if isinstance(total, (int, float)) and not isinstance(total, bool) else None,
            limit=payload.get("limit") if isinstance(payload.get("limit"), int) else None,
            offset=payload.get("offset") if isinstance(payload.get("offset"), int) else None,
            meta=meta,
        )

    # ------------------------------------------------------------------ 写侧（采购单）
    def post_json(
        self,
        contract_key: str,
        payload: Mapping[str, Any] | None = None,
        *,
        path_params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """调用写接口（POST）并返回完整 JSON。

        与只读 GET 的差异：不自动重试（非幂等 POST 重试可能重复建单），
        由调用方先做幂等查询再决定是否重试；401 会刷新 token 重试一次。
        """
        with timed("erp_write", contract_key) as slot:
            try:
                contract = get_contract(contract_key)
                if contract.method != "POST":
                    raise ERPValidationError(f"接口 {contract.key} 为 {contract.method}，不能通过 post_json 调用")
                body = contract.validate_payload(payload)
                url = f"{self._base_url}{contract.format_path(**(path_params or {}))}"
                refreshed = False
                while True:
                    headers = {"Accept": "application/json", "Content-Type": "application/json"}
                    if contract.auth == "bearer":
                        headers["Authorization"] = f"Bearer {self._ensure_token()}"
                    resp = self._send("POST", url, json_body=body, headers=headers, retry=False)
                    if resp.status_code == 401 and contract.auth == "bearer" and not refreshed:
                        refreshed = True
                        self.invalidate_token()
                        self._logger.info("ERP 写接口返回 401，刷新 token 后重试一次: %s", contract.path)
                        continue
                    break
                parsed = self._parse_json(resp, contract.path)
                if resp.status_code not in (200, 201):
                    self._raise_http_error(resp.status_code, parsed, contract.path)
                if isinstance(parsed, dict) and "code" in parsed and parsed.get("code") not in (0, 200, None):
                    self._raise_business_error(parsed.get("code"), parsed.get("message"), resp.status_code, contract.path)
                if not isinstance(parsed, dict):
                    raise ERPParseError(f"接口 {contract.path} 响应顶层不是 JSON 对象", path=contract.path)
                return parsed
            except Exception:
                slot["status"] = "error"
                raise

    def health(self) -> dict[str, Any]:
        return self.get_raw("health")

    def me(self) -> dict[str, Any]:
        return self.get_raw("me")

    # ------------------------------------------------------------------ 内部传输
    def _authorized_get(self, contract: ERPContract, params: Mapping[str, Any]) -> dict[str, Any]:
        url = f"{self._base_url}{contract.path}"
        refreshed = False
        while True:
            headers = {"Accept": "application/json"}
            if contract.auth == "bearer":
                headers["Authorization"] = f"Bearer {self._ensure_token()}"
            resp = self._send("GET", url, params=params, headers=headers)
            if resp.status_code == 401 and contract.auth == "bearer" and not refreshed:
                refreshed = True
                self.invalidate_token()
                self._logger.info("ERP 返回 401，刷新 token 后重试一次: %s", contract.path)
                continue
            break
        payload = self._parse_json(resp, contract.path)
        if resp.status_code != 200:
            self._raise_http_error(resp.status_code, payload, contract.path)
        if not isinstance(payload, dict):
            raise ERPParseError(f"接口 {contract.path} 响应顶层不是 JSON 对象", path=contract.path)
        if "code" in payload and payload.get("code") not in (0, 200, None):
            self._raise_business_error(payload.get("code"), payload.get("message"), resp.status_code, contract.path)
        return payload

    def _send(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, Any] | None = None,
        json_body: Mapping[str, Any] | None = None,
        headers: Mapping[str, str] | None = None,
        retry: bool = True,
    ) -> Any:
        attempts = (self._max_retries + 1) if retry else 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            started = self._time()
            try:
                resp = self._session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=self._timeout,
                    verify=self._verify_ssl,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    self._sleep(self._backoff * (2 ** attempt))
                    continue
                raise ERPTransportError(
                    f"ERP {method} 请求失败（{type(exc).__name__}）：{self._safe_path(url)}"
                ) from exc
            elapsed_ms = int((self._time() - started) * 1000)
            self._logger.debug(
                "ERP %s %s -> %s (%dms, %dB)",
                method,
                self._safe_path(url),
                getattr(resp, "status_code", "?"),
                elapsed_ms,
                len(getattr(resp, "content", b"") or b""),
            )
            if getattr(resp, "status_code", 0) in _RETRYABLE_STATUS and attempt + 1 < attempts:
                self._sleep(self._backoff * (2 ** attempt))
                continue
            return resp
        raise ERPTransportError(f"ERP {method} 重试耗尽：{self._safe_path(url)}")  # pragma: no cover

    def _safe_path(self, url: str) -> str:
        if url.startswith(self._base_url):
            return url[len(self._base_url):] or "/"
        return url.split("?", 1)[0]

    @staticmethod
    def _parse_json(resp: Any, path: str) -> Any:
        try:
            return resp.json()
        except Exception as exc:  # noqa: BLE001 - 统一转为解析错误
            raise ERPParseError(f"接口 {path} 响应不是合法 JSON", path=path) from exc

    def _raise_http_error(self, status: int, payload: Any, path: str) -> None:
        message = None
        if isinstance(payload, dict):
            message = payload.get("message")
        if not message:
            message = f"HTTP {status}"
        if 200 <= status < 300:
            code = payload.get("code") if isinstance(payload, dict) else None
            self._raise_business_error(code, message, status, path)
        self._raise_business_error(status, str(message), status, path, status_override=status)

    def _raise_business_error(
        self,
        code: Any,
        message: Any,
        status: int,
        path: str,
        *,
        status_override: int | None = None,
    ) -> None:
        status = status_override if status_override is not None else status
        msg = str(message or "ERP 返回错误")
        if status == 401 or code == 401:
            raise ERPAuthError(msg, code=code, status=status, path=path)
        if status == 403 or code == 403:
            raise ERPScopeError(msg, code=code, status=status, path=path)
        if status == 404 or code == 404:
            raise ERPNotFoundError(msg, code=code, status=status, path=path)
        if status in (400, 422) or code in (400, 422):
            raise ERPValidationError(msg, code=code, status=status, path=path)
        raise ERPError(msg, code=code, status=status, path=path)

    def close(self) -> None:
        close = getattr(self._session, "close", None)
        if callable(close):
            close()
