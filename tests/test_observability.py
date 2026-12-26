"""轻量可观测性（指标记录/聚合 + ERP/LLM 埋点）测试。"""
import json

import pytest

from src.adapters.erp_client import ERPClient
from src.adapters.llm_client import LLMError, OpenAICompatibleLLM
from src.observability import configure_metrics, metrics_summary, record_metric, reset_metrics, timed
from tests.fakes import FakeResponse, FakeSession, make_client


@pytest.fixture(autouse=True)
def _clean_metrics():
    reset_metrics()
    yield
    reset_metrics()


def _by_key(rows):
    return {(r["category"], r["name"]): r for r in rows}


def test_record_and_summarize_metrics_persisted_jsonl(tmp_path):
    path = tmp_path / "metrics.jsonl"
    configure_metrics(path)
    record_metric("erp", "products", duration_ms=12.5, status="ok")
    record_metric("erp", "products", duration_ms=7.5, status="error", meta={"error": "ERPTransportError"})
    record_metric("agent", "supply_chain", duration_ms=30, status="ok", meta={"outcome": "PENDING_APPROVAL"})

    rows = _by_key(metrics_summary())
    erp = rows[("erp", "products")]
    assert erp["calls"] == 2 and erp["errors"] == 1
    assert erp["avg_ms"] == 10.0 and erp["max_ms"] == 12.5
    assert erp["error_rate_pct"] == 50.0
    assert erp["last_ts"]

    agent = rows[("agent", "supply_chain")]
    assert agent["calls"] == 1 and agent["errors"] == 0 and agent["avg_ms"] == 30.0

    # 落盘为 JSONL，包含非敏感元数据，不含凭据/请求体
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 3
    assert lines[1]["status"] == "error" and lines[1]["meta"] == {"error": "ERPTransportError"}
    assert "authorization" not in path.read_text(encoding="utf-8").lower()


def test_timed_records_success_and_error_and_reraises():
    configure_metrics(None)
    with timed("tool", "ok_tool", meta={"k": 1}) as slot:
        slot["outcome"] = "done"
    with pytest.raises(RuntimeError):
        with timed("tool", "bad_tool"):
            raise RuntimeError("boom")
    rows = _by_key(metrics_summary())
    ok = rows[("tool", "ok_tool")]
    bad = rows[("tool", "bad_tool")]
    assert ok["calls"] == 1 and ok["errors"] == 0 and ok["avg_ms"] is not None
    assert bad["calls"] == 1 and bad["errors"] == 1 and bad["error_rate_pct"] == 100.0


def test_erp_client_hook_records_success_and_failure(tmp_path):
    configure_metrics(tmp_path / "metrics.jsonl")
    ok_session = FakeSession([FakeResponse(200, {"status": "ok"})])
    make_client(ok_session).health()
    fail_session = FakeSession([FakeResponse(500, {"code": 500, "message": "boom"})])
    with pytest.raises(Exception):
        make_client(fail_session).health()

    rows = _by_key(metrics_summary())
    health = rows[("erp", "health")]
    assert health["calls"] == 2 and health["errors"] == 1
    assert health["avg_ms"] is not None and health["max_ms"] is not None


def test_llm_hook_records_success_and_http_error(tmp_path):
    configure_metrics(tmp_path / "metrics.jsonl")
    ok = OpenAICompatibleLLM(
        api_key="k", base_url="https://llm.example/v1", model="demo-model",
        session=FakeSession([FakeResponse(200, {"choices": [{"message": {"content": "hi"}}]})]),
    )
    assert ok.complete("hello") == "hi"
    bad = OpenAICompatibleLLM(
        api_key="k", base_url="https://llm.example/v1", model="demo-model",
        session=FakeSession([FakeResponse(500, {"error": "down"})]),
    )
    with pytest.raises(LLMError):
        bad.complete("hello")

    rows = _by_key(metrics_summary())
    llm = rows[("llm", "demo-model")]
    assert llm["calls"] == 2 and llm["errors"] == 1
    assert "k" not in json.dumps(metrics_summary())  # 凭据不得进入指标
