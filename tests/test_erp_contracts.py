import pytest

from src.adapters.erp_contracts import BY_KEY, BY_PATH, CONTRACTS, get_contract, listable_contracts
from src.domain.errors import ERPValidationError


def test_30_contracts_registered_in_order():
    # 27 只读 GET + access_token 认证 + 2 个采购写接口（创建 / 作废）
    assert len(CONTRACTS) == 30
    assert [c.index for c in CONTRACTS] == list(range(1, 31))
    assert len(BY_KEY) == 30 and len(BY_PATH) == 29  # 采购单路径 GET/POST 共用同一路径
    assert get_contract("purchase_orders").path == get_contract("purchase_orders_create").path
    writes = [c for c in CONTRACTS if c.method == "POST"]
    assert {c.key for c in writes} == {"access_token", "purchase_orders_create", "purchase_orders_void"}


def test_get_contract_unknown_key_raises():
    with pytest.raises(ERPValidationError):
        get_contract("nope")


def test_listable_contracts_are_get_only():
    listed = listable_contracts()
    assert len(listed) == 27
    assert all(c.method == "GET" for c in listed)
    assert "access_token" not in {c.key for c in listed}


def test_measured_whitelists_for_9_new_interfaces():
    assert get_contract("ad_report").params == ("date_from", "date_to", "kind", "granularity", "store_name")
    assert get_contract("ad_report").smoke_params() == {}
    assert get_contract("ad_traffic").params == (
        "dimension", "date_from", "date_to", "campaign_id", "sku", "limit", "offset"
    )
    assert get_contract("inventory_aging").params == ("sku", "bucket", "limit", "offset")
    assert "wid" not in get_contract("inventory_aging").params
    assert "as_of" not in get_contract("inventory_aging").params
    assert get_contract("commercial_invoices").params == (
        "invoice_no", "status", "source_resource", "source_id", "limit", "offset"
    )
    assert "direction" not in get_contract("commercial_invoices").params
    assert get_contract("customer_voice").params == (
        "kind", "date_from", "date_to", "store_id", "record_id", "rating", "visibility", "history",
        "limit", "offset",
    )
    assert get_contract("customer_voice").max_limit == 100
    assert get_contract("sales_policies").params == ("kind", "policy_no", "history", "limit", "offset")
    assert get_contract("sales_policies").smoke_params() == {"kind": "promotion", "limit": 1}
    assert get_contract("sales_policies").max_limit == 100
    assert get_contract("sales_returns").params == ("state", "order_id", "limit", "offset")
    assert "return_no" not in get_contract("sales_returns").params
    assert get_contract("exchange_rates").params == ("base_currency", "quote_currency", "effective_date", "limit", "offset")
    assert get_contract("exchange_rates_history").params == ("order_id", "order_sn", "limit", "offset")
    assert get_contract("accounts_receivable").params == ("order_sn", "currency", "limit", "offset")
    assert get_contract("accounts_payable").params == ("order_sn", "currency", "limit", "offset")


def test_smoke_params_always_valid():
    for contract in CONTRACTS:
        if contract.method != "GET":
            continue
        smoke = contract.smoke_params()
        contract.validate_params(smoke)  # 不抛错即合法
        if contract.paginated:
            assert smoke == {**dict(contract.smoke_defaults), "limit": 1}
        else:
            assert smoke == dict(contract.smoke_defaults)


def test_validate_params_unknown_and_none():
    contract = get_contract("inventory")
    assert contract.validate_params({"sku": "A", "limit": None}) == {"sku": "A"}
    with pytest.raises(ERPValidationError) as ei:
        contract.validate_params({"unknown_param": 1})
    assert "不支持参数" in str(ei.value)


@pytest.mark.parametrize("bad_limit", [0, 201, -1, True, "abc", 1.5])
def test_limit_bounds(bad_limit):
    contract = get_contract("products")
    with pytest.raises(ERPValidationError):
        contract.validate_params({"limit": bad_limit})


def test_limit_and_offset_boundaries():
    contract = get_contract("products")
    assert contract.validate_params({"limit": 1, "offset": 0}) == {"limit": 1, "offset": 0}
    assert contract.validate_params({"limit": 200, "offset": 100}) == {"limit": 200, "offset": 100}
    assert contract.validate_params({"limit": "50"}) == {"limit": 50}
    with pytest.raises(ERPValidationError):
        contract.validate_params({"offset": -1})


def test_ad_report_rejects_limit_locally():
    contract = get_contract("ad_report")
    with pytest.raises(ERPValidationError):
        contract.validate_params({"limit": 1})
