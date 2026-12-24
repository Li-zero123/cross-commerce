import pytest
import requests

from src.adapters.erp_client import ERPClient
from src.domain.errors import (
    ERPAuthError,
    ERPParseError,
    ERPScopeError,
    ERPTransportError,
    ERPValidationError,
)
from tests.fakes import Clock, FakeResponse, FakeSession, make_client, page_ok, token_ok


def test_health_needs_no_token_and_sends_no_auth_header():
    session = FakeSession([FakeResponse(200, {"status": "ok", "version": "5.1.0", "schema_version": 5})])
    client = make_client(session)
    data = client.health()
    assert data["status"] == "ok"
    assert len(session.calls) == 1
    assert "Authorization" not in session.calls[0]["headers"]
    assert session.calls[0]["verify"] is True


def test_verify_ssl_false_passed_to_transport():
    session = FakeSession([FakeResponse(200, {"status": "ok"})])
    client = make_client(session, verify_ssl=False)
    client.health()
    assert session.calls[0]["verify"] is False


def test_token_is_cached_and_reused():
    session = FakeSession([
        token_ok("tok-A"),
        page_ok([{"id": 1}], 2, 1, 0),
        page_ok([{"id": 2}], 2, 1, 1),
    ])
    client = make_client(session)
    first = client.get_page("stock_transfers", {"limit": 1, "offset": 0})
    second = client.get_page("stock_transfers", {"limit": 1, "offset": 1})
    assert [r["id"] for r in first.items] == [1]
    assert [r["id"] for r in second.items] == [2]
    assert first.total == 2 and first.has_more is True
    assert second.has_more is False
    posts = [c for c in session.calls if c["method"] == "POST"]
    assert len(posts) == 1
    assert posts[0]["json"] == {"appId": "admin", "appSecret": "secret"}
    assert session.calls[1]["headers"]["Authorization"] == "Bearer tok-A"
    assert session.calls[1]["url"].endswith("/api/v1/stock/transfers")


def test_token_refreshes_after_expiry():
    clock = Clock()
    session = FakeSession([
        token_ok("t1", 3600),
        page_ok([{"id": 1}], 1, 1, 0),
        token_ok("t2", 3600),
        page_ok([{"id": 2}], 1, 1, 0),
    ])
    client = make_client(session, clock=clock)
    client.get_page("stock_transfers", {"limit": 1})
    clock.advance(3600)  # 超过 3600 - 60 的缓存有效期
    client.get_page("stock_transfers", {"limit": 1})
    assert session.calls[1]["headers"]["Authorization"] == "Bearer t1"
    assert session.calls[3]["headers"]["Authorization"] == "Bearer t2"
    assert sum(1 for c in session.calls if c["method"] == "POST") == 2


def test_401_refreshes_token_once_and_retries():
    session = FakeSession([
        token_ok("old"),
        FakeResponse(401, {"code": 401, "message": "token expired", "data": None}),
        token_ok("new"),
        page_ok([{"id": 1}], 1, 1, 0),
    ])
    client = make_client(session)
    page = client.get_page("stock_transfers", {"limit": 1})
    assert page.total == 1
    assert sum(1 for c in session.calls if c["method"] == "POST") == 2
    assert session.calls[3]["headers"]["Authorization"] == "Bearer new"


def test_403_raises_scope_error_without_retry():
    session = FakeSession([token_ok(), FakeResponse(403, {"code": 403, "message": "scope_denied", "data": None})])
    client = make_client(session)
    with pytest.raises(ERPScopeError) as ei:
        client.get_page("audit_logs", {"limit": 1})
    assert "scope_denied" in str(ei.value)
    assert ei.value.status == 403
    assert len(session.calls) == 2


def test_400_envelope_message_surfaces():
    session = FakeSession([token_ok(), FakeResponse(400, {"code": 400, "message": "广告维度无效", "data": None})])
    client = make_client(session)
    with pytest.raises(ERPValidationError) as ei:
        client.get_page("ad_traffic", {"dimension": "search_terms"})
    assert "广告维度无效" in str(ei.value)
    assert ei.value.status == 400


def test_5xx_is_retried_then_succeeds():
    sleeps: list[float] = []
    session = FakeSession([
        token_ok(),
        FakeResponse(500, {"code": 500, "message": "boom"}),
        page_ok([{"id": 1}], 1, 1, 0),
    ])
    client = make_client(session, sleeps=sleeps)
    page = client.get_page("stock_transfers", {"limit": 1})
    assert page.total == 1
    assert len(sleeps) == 1


def test_timeout_exhausts_retries_and_raises_transport_error():
    sleeps: list[float] = []
    session = FakeSession([
        requests.exceptions.Timeout("t1"),
        requests.exceptions.Timeout("t2"),
        requests.exceptions.Timeout("t3"),
    ])
    client = make_client(session, sleeps=sleeps, max_retries=2)
    with pytest.raises(ERPTransportError):
        client.health()
    assert len(session.calls) == 3
    assert len(sleeps) == 2


def test_invalid_json_raises_parse_error():
    session = FakeSession([FakeResponse(200, raw_text="<html>bad gateway</html>")])
    client = make_client(session)
    with pytest.raises(ERPParseError):
        client.health()


def test_local_whitelist_rejects_before_any_network_call():
    session = FakeSession([])
    client = make_client(session)
    for contract_key, params in [
        ("ad_report", {"limit": 1}),
        ("inventory", {"limit": 201}),
        ("inventory", {"limit": 0}),
        ("inventory", {"offset": -1}),
        ("inventory", {"limit": "abc"}),
        ("ad_traffic", {"currency": "USD"}),
    ]:
        with pytest.raises(ERPValidationError):
            client.get_raw(contract_key, params)
    assert session.calls == []


def test_ad_report_bare_call_sends_no_limit():
    payload = {
        "source_count": 22333,
        "metrics": [["广告花费", "$5,531,217.81", "USD，当前筛选"]],
        "summary": {"headers": [], "rows": []},
    }
    session = FakeSession([token_ok(), FakeResponse(200, payload)])
    client = make_client(session)
    data = client.get_raw("ad_report")
    assert data["source_count"] == 22333
    assert session.calls[1]["params"] == {}
    assert session.calls[1]["url"].endswith("/api/v1/ad-report")


def test_aggregate_endpoint_get_page_rejects_missing_items():
    session = FakeSession([token_ok(), FakeResponse(200, {"source_count": 1, "metrics": []})])
    client = make_client(session)
    with pytest.raises(ERPParseError):
        client.get_page("ad_report")


def test_missing_credentials_raise_auth_error_without_network():
    session = FakeSession([])
    client = ERPClient(base_url="https://erp.test", session=session)
    with pytest.raises(ERPAuthError):
        client.me()
    assert session.calls == []


def test_auth_failure_raises_auth_error():
    session = FakeSession([FakeResponse(200, {"code": 401, "message": "账号或密码错误", "data": None})])
    client = make_client(session)
    with pytest.raises(ERPAuthError) as ei:
        client.authenticate()
    assert "账号或密码错误" in str(ei.value)


def test_close_closes_session():
    session = FakeSession([])
    make_client(session).close()
    assert session.closed is True
