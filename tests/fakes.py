"""测试替身：假会话、假响应与可控时钟（不访问真实 ERP）。"""
from __future__ import annotations

import json
from typing import Any


class Clock:
    def __init__(self, start: float = 1000.0) -> None:
        self.t = float(start)

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, *, raw_text: str | None = None) -> None:
        self.status_code = status_code
        if raw_text is not None:
            self.text = raw_text
        elif payload is not None:
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self.text = ""
        self.content = self.text.encode("utf-8")
        self.headers = {"content-type": "application/json"}

    def json(self) -> Any:
        return json.loads(self.text)


class FakeSession:
    """按顺序返回预置响应；记录每次请求；空队列时抛 AssertionError 防止意外联网。"""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self._responses = list(responses or [])
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        params: Any = None,
        json: Any = None,
        headers: Any = None,
        timeout: Any = None,
        verify: Any = None,
    ) -> Any:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": params,
                "json": json,
                "headers": dict(headers or {}),
                "timeout": timeout,
                "verify": verify,
            }
        )
        if not self._responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def close(self) -> None:
        self.closed = True


def token_ok(token: str = "tok-1", expires_in: int = 7200) -> FakeResponse:
    return FakeResponse(
        200,
        {"code": 0, "message": "ok", "data": {"access_token": token, "refresh_token": "refresh-1", "expires_in": expires_in}},
    )


def page_payload(items: list[dict[str, Any]], total: int, limit: int, offset: int) -> dict[str, Any]:
    return {"items": items, "total": total, "limit": limit, "offset": offset}


def page_ok(items: list[dict[str, Any]], total: int, limit: int, offset: int) -> FakeResponse:
    return FakeResponse(200, page_payload(items, total, limit, offset))


def make_client(session: Any, *, clock: Clock | None = None, sleeps: list[float] | None = None, **kwargs: Any):
    from src.adapters.erp_client import ERPClient

    return ERPClient(
        base_url=kwargs.pop("base_url", "https://erp.test/lingxing-erp"),
        app_id=kwargs.pop("app_id", "admin"),
        app_secret=kwargs.pop("app_secret", "secret"),
        session=session,
        time_fn=clock or Clock(),
        sleep_fn=(sleeps if sleeps is not None else []).append,
        backoff_seconds=0.01,
        **kwargs,
    )
