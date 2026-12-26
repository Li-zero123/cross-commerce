"""29 个 ERP 接口契约表（27 个只读 GET + 1 个认证 POST + 1 个采购写 POST）。

参数集合来源：
- #1–#17：`docs/ERP接口测试记录.xlsx` 参数说明（17 个已实测 HTTP 200）；
- #18–#26：2026-12-24 方案 A 只读实测白名单（见 `docs/ERP接口契约补齐_9接口.md`）；
- #27–#28：2026-12-26 按 `docs/ERP-OpenAPI.yaml`（v5.1.0）新增 customer-voice / sales-policies；
  同时 commercial-invoices 增加 invoice_no / source_resource / source_id（支持逐单发票匹配）。
分页规则：`limit` 1–200（部分接口实测上限 100），超限 ERP 返回 400「分页越界」；`offset >= 0`。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from src.domain.errors import ERPValidationError

MAX_LIMIT = 200

_INVENTORY_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "batch_no", "wid",
    "warehouse_name", "product_id", "sku", "fnsku", "store_id", "store_name", "source_batch_no",
    "order_sn", "view", "match", "inventory_scope",
)
_PRODUCTS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "sku", "name",
    "model", "category", "product_type", "identifier", "unit", "material", "brand", "tag",
    "developer", "owner", "description", "supplier_name", "moq", "procurement_lead_days",
    "default_carton_qty", "carton_length", "carton_width", "carton_height", "carton_weight",
    "hs_code", "customs_name", "customs_price", "origin_country", "qc_method", "qc_standard",
    "image_url", "match",
)
_SUPPLIERS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "supplier_code",
    "name", "level", "contact", "phone", "purchase_user", "status_text", "match",
)
_REPLENISHMENT_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "recommendation_no",
    "sku", "fnsku", "store_name", "urgency", "daily_sales", "local_available", "fba_available",
    "inbound", "overseas_available", "overseas_inbound", "pending_inspection", "local_inbound",
    "fba_inbound", "lead_days", "safety_days", "moq", "suggested_qty", "suggested_purchase_date",
    "stockout_date", "purchase_frequency", "replenishment_mode", "status_text", "generated_at",
    "match",
)
_SALES_ORDERS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "order_sn",
    "platform_order_sn", "platform", "store_name", "site", "country", "buyer", "phone",
    "shipping_address", "status_text", "fulfillment_status", "payment_status", "order_time",
    "currency", "shipping_warehouse", "delivery_method", "tracking_no", "carrier", "refund_status",
    "remark", "view", "match",
)
_SHIPMENTS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "shipment_id",
    "shipment_type", "shipment_name", "warehouse_name", "destination", "country", "site",
    "carrier", "amazon_status", "status_text", "tracking_no", "logistics_channel", "box_count",
    "total_weight", "total_volume", "head_freight", "expected_ship_date", "expected_arrival_date",
    "received_qty", "created_at", "match",
)
_PURCHASE_ORDERS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "order_sn",
    "custom_order_sn", "supplier_id", "supplier_name", "warehouse_name", "status_text", "order_time",
    "purchase_currency", "purchase_user", "planned_arrival", "payment_status", "tax_rate", "freight",
    "other_fee", "allocation_method", "logistics_provider", "tracking_no", "qc_type", "received_qty",
    "pending_qty", "payment_plan", "source_plan_no", "remark", "match",
)
_APPROVALS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "request_no",
    "business_type", "business_no", "status_text", "applicant", "approver", "submitted_at",
    "decided_at", "match",
)
_AUDIT_LOGS_PARAMS = (
    "limit", "offset", "q", "field", "ids", "status", "date_from", "date_to", "method", "path",
    "actor", "payload", "created_at", "match",
)
_CUSTOMER_VOICE_PARAMS = (
    "kind", "date_from", "date_to", "store_id", "record_id", "rating", "visibility", "history",
    "limit", "offset",
)
_SALES_POLICIES_PARAMS = ("kind", "policy_no", "history", "limit", "offset")


@dataclass(frozen=True)
class ERPContract:
    key: str
    index: int
    name: str
    category: str
    description: str
    method: str
    path: str
    auth: str  # "none" | "bearer" | "body"
    params: tuple[str, ...] = ()
    paginated: bool = True
    max_limit: int = MAX_LIMIT
    whitelist_source: str = "excel"
    notes: tuple[str, ...] = field(default_factory=tuple)
    smoke_defaults: tuple[tuple[str, Any], ...] = ()
    write_fields: tuple[str, ...] = ()          # 写接口允许的顶层字段（白名单）
    write_item_fields: tuple[str, ...] = ()     # 写接口 item_list 子字段白名单
    path_params: tuple[str, ...] = ()           # 路径参数占位符，如 ("id",)

    @property
    def allowed_params(self) -> frozenset[str]:
        return frozenset(self.params)

    def validate_params(self, params: Mapping[str, Any] | None) -> dict[str, Any]:
        """严格参数白名单校验 + 分页边界校验，返回去掉 None 的清理后参数。"""
        clean: dict[str, Any] = {}
        for key, value in (params or {}).items():
            if value is None:
                continue
            if key not in self.allowed_params:
                allowed = ", ".join(self.params) if self.params else "无"
                raise ERPValidationError(
                    f"接口 {self.key}（{self.path}）不支持参数 '{key}'；允许参数：{allowed}",
                    status=400,
                    path=self.path,
                )
            if key in ("limit", "offset"):
                clean[key] = self._validate_paging(key, value)
            else:
                clean[key] = value
        return clean

    def _validate_paging(self, key: str, value: Any) -> int:
        if isinstance(value, bool) or isinstance(value, float):
            raise ERPValidationError(f"分页参数 {key} 非法: {value!r}", status=400, path=self.path)
        try:
            num = int(value)
        except (TypeError, ValueError) as exc:
            raise ERPValidationError(f"分页参数 {key} 必须为整数: {value!r}", status=400, path=self.path) from exc
        if key == "limit" and not (1 <= num <= self.max_limit):
            raise ERPValidationError(
                f"分页越界：limit 必须在 1–{self.max_limit} 之间，收到 {num}", status=400, path=self.path
            )
        if key == "offset" and num < 0:
            raise ERPValidationError(f"分页参数 offset 不能为负: {num}", status=400, path=self.path)
        return num

    def validate_payload(self, payload: Mapping[str, Any] | None) -> dict[str, Any]:
        """写接口请求体白名单校验：未知字段直接拒绝（ERP 侧同样会 400，本地先拦）。"""
        if payload is None:
            return {}
        if not isinstance(payload, Mapping):
            raise ERPValidationError(f"接口 {self.key} 的请求体必须是 JSON 对象", status=400, path=self.path)
        if not self.write_fields:
            if not payload:
                return {}  # 无请求体的写动作（如作废工作流）
            raise ERPValidationError(f"接口 {self.key} 未登记可写字段白名单", status=400, path=self.path)
        clean: dict[str, Any] = {}
        for key, value in payload.items():
            if value is None:
                continue
            if key not in self.write_fields:
                raise ERPValidationError(
                    f"接口 {self.key}（{self.path}）不支持写入字段 '{key}'；允许字段：{', '.join(self.write_fields)}",
                    status=400,
                    path=self.path,
                )
            if key == "item_list":
                clean[key] = self._validate_item_list(value)
            else:
                clean[key] = value
        return clean

    def _validate_item_list(self, value: Any) -> list[dict[str, Any]]:
        if not isinstance(value, (list, tuple)):
            raise ERPValidationError("item_list 必须是数组", status=400, path=self.path)
        rows: list[dict[str, Any]] = []
        for raw in value:
            if not isinstance(raw, Mapping):
                raise ERPValidationError("item_list 元素必须是对象", status=400, path=self.path)
            row: dict[str, Any] = {}
            for key, item in raw.items():
                if item is None:
                    continue
                if self.write_item_fields and key not in self.write_item_fields:
                    raise ERPValidationError(
                        f"item_list 不支持字段 '{key}'；允许字段：{', '.join(self.write_item_fields)}",
                        status=400,
                        path=self.path,
                    )
                row[key] = item
            rows.append(row)
        return rows

    def format_path(self, **path_params: Any) -> str:
        """渲染含占位符的路径（写接口用），缺参数直接本地拒绝。"""
        if not self.path_params:
            return self.path
        values = {k: v for k, v in path_params.items() if v is not None}
        missing = [k for k in self.path_params if k not in values]
        if missing:
            raise ERPValidationError(
                f"接口 {self.key}（{self.path}）缺少路径参数：{', '.join(missing)}", status=400, path=self.path
            )
        return self.path.format(**values)

    def smoke_params(self) -> dict[str, Any]:
        """冒烟探测用最小安全参数：分页接口带 limit=1，其余空参数；有必填查询参数的契约带默认值。"""
        params: dict[str, Any] = {k: v for k, v in self.smoke_defaults}
        if self.paginated:
            params["limit"] = 1
        return params


_CONTRACTS: tuple[ERPContract, ...] = (
    ERPContract(
        key="health", index=1, name="健康检查", category="系统",
        description="返回服务状态、版本与 schema_version",
        method="GET", path="/api/health", auth="none", paginated=False,
    ),
    ERPContract(
        key="access_token", index=2, name="本地认证获取 access-token", category="认证",
        description="Body 传 appId/appSecret，返回 access_token（expires_in=7200）",
        method="POST", path="/api/auth-server/oauth/access-token", auth="body",
        params=("appId", "appSecret"), paginated=False,
    ),
    ERPContract(
        key="me", index=3, name="当前管理员信息", category="认证",
        description="当前管理员角色与租户范围",
        method="GET", path="/api/v1/me", auth="bearer", paginated=False,
    ),
    ERPContract(
        key="inventory", index=4, name="库存查询", category="库存",
        description="本地/FBA/海外仓库存",
        method="GET", path="/api/v1/inventory", auth="bearer",
        params=_INVENTORY_PARAMS,
    ),
    ERPContract(
        key="stock_balances", index=5, name="库存批次质量分类", category="库存",
        description="可用/次品/不可用库存批次",
        method="GET", path="/api/v1/stock/balances", auth="bearer",
        params=("limit", "offset", "warehouse_name"),
    ),
    ERPContract(
        key="stock_transfers", index=6, name="调拨在途", category="库存",
        description="调拨在途与接收状态",
        method="GET", path="/api/v1/stock/transfers", auth="bearer",
        params=("limit", "offset"),
    ),
    ERPContract(
        key="products", index=7, name="商品主数据", category="商品",
        description="成本/售价/MOQ/交期/箱规等",
        method="GET", path="/api/v1/products", auth="bearer",
        params=_PRODUCTS_PARAMS,
    ),
    ERPContract(
        key="suppliers", index=8, name="供应商主数据", category="供应商",
        description="供应商档案与等级",
        method="GET", path="/api/v1/suppliers", auth="bearer",
        params=_SUPPLIERS_PARAMS,
    ),
    ERPContract(
        key="supplier_quotes", index=9, name="供应商报价", category="供应商",
        description="报价与版本历史（取最新 version + enabled）",
        method="GET", path="/api/v1/supplier-quotes", auth="bearer",
        params=("quote_no", "supplier_code", "sku", "history", "limit", "offset"),
        max_limit=100,
        notes=("business key: 最新 version + enabled", "实测分页上限 limit=100（>100 返回 400 分页参数越界）"),
    ),
    ERPContract(
        key="replenishment", index=10, name="补货建议", category="补货",
        description="ERP 自带日均销量/在途/建议补货量（仅口径对比）",
        method="GET", path="/api/v1/replenishment", auth="bearer",
        params=_REPLENISHMENT_PARAMS,
        notes=("suggested_qty 仅作口径对比，不作本平台建议量",),
    ),
    ERPContract(
        key="sales_orders", index=11, name="销售订单", category="销售",
        description="含 item_list 明细与 economics 经济快照，约 115 万单，必须条件下推",
        method="GET", path="/api/v1/sales-orders", auth="bearer",
        params=_SALES_ORDERS_PARAMS,
        notes=(
            "约 1,154,496 单",
            "销量聚合：item_list.quantity + order_time，剔除取消",
            "实测 q + field=sku 可按 SKU 过滤（2026-12-25 复核）",
            "economics 仅部分订单返回：缺失标缺经济快照，不按 0 成本/0 预期",
        ),
    ),
    ERPContract(
        key="sales_report", index=12, name="销售与贡献利润汇总", category="销售",
        description="服务端聚合销售与贡献利润",
        method="GET", path="/api/v1/sales-report", auth="bearer",
        paginated=False,
        params=("kind", "granularity", "store_name", "site", "sku", "date_from", "date_to"),
        notes=(
            "kind=profit 返回展示型 metrics（净结算/平台费用/售出成本/贡献利润）与按日 summary",
            "metrics 为展示字符串，仅作口径对照；金额以订单 economics 明细为准",
        ),
    ),
    ERPContract(
        key="dashboard", index=13, name="仪表盘", category="报表",
        description="净销售/趋势/告警聚合",
        method="GET", path="/api/v1/dashboard", auth="bearer",
        paginated=False,
    ),
    ERPContract(
        key="shipments", index=14, name="货件", category="物流",
        description="在途货件与预计到达时间",
        method="GET", path="/api/v1/shipments", auth="bearer",
        params=_SHIPMENTS_PARAMS,
    ),
    ERPContract(
        key="purchase_orders", index=15, name="采购单查询", category="采购",
        description="采购单；custom_order_sn 可作幂等键（只读，不产生写单）",
        method="GET", path="/api/v1/purchase-orders", auth="bearer",
        params=_PURCHASE_ORDERS_PARAMS,
        notes=("只读查询；无写侧调用",),
    ),
    ERPContract(
        key="approvals", index=16, name="审批单查询", category="审批",
        description="审批链与审批结果",
        method="GET", path="/api/v1/approvals", auth="bearer",
        params=_APPROVALS_PARAMS,
    ),
    ERPContract(
        key="audit_logs", index=17, name="审计日志查询", category="审计",
        description="ERP 审计留痕",
        method="GET", path="/api/v1/audit-logs", auth="bearer",
        params=_AUDIT_LOGS_PARAMS,
    ),
    ERPContract(
        key="exchange_rates", index=18, name="汇率配置", category="财务",
        description="生效汇率配置（仅未来/当前换算，不得回填历史订单）",
        method="GET", path="/api/v1/exchange-rates", auth="bearer",
        params=("base_currency", "quote_currency", "effective_date", "limit", "offset"),
        whitelist_source="measured",
        notes=("实测 total=1：USD→CNY 7.12000000", "不得覆盖历史订单单保存汇率"),
    ),
    ERPContract(
        key="exchange_rates_history", index=19, name="订单历史汇率", category="财务",
        description="按单保存的历史汇率证据",
        method="GET", path="/api/v1/exchange-rates/history", auth="bearer",
        params=("order_id", "order_sn", "limit", "offset"),
        whitelist_source="measured",
        notes=("实测采样 rate=null、evidence_status=missing → 命中「缺汇率即停」",),
    ),
    ERPContract(
        key="commercial_invoices", index=20, name="商业发票", category="财务",
        description="销售/采购商业发票（status: draft/confirmed/void）",
        method="GET", path="/api/v1/commercial-invoices", auth="bearer",
        params=("invoice_no", "status", "source_resource", "source_id", "limit", "offset"),
        whitelist_source="measured",
        notes=(
            "direction 非白名单参数；void 不计入有效结算",
            "实测 source_resource + source_id 可按原单逐单查询（sales-orders / purchase-orders），用于逐单发票匹配",
        ),
    ),
    ERPContract(
        key="accounts_receivable", index=21, name="应收账款", category="财务",
        description="应收余额与凭证关联；order_sn 为对账匹配键入口",
        method="GET", path="/api/v1/accounts-receivable", auth="bearer",
        params=("order_sn", "currency", "limit", "offset"),
        whitelist_source="measured",
        max_limit=100,
        notes=("返回顶层 kind=receivable", "实测 limit 上限 100（101 返回 400 分页参数越界）；按 order_sn 逐单查询", "无期间字段：周期按订单归属月归属"),
    ),
    ERPContract(
        key="accounts_payable", index=22, name="应付账款", category="财务",
        description="应付余额与凭证关联",
        method="GET", path="/api/v1/accounts-payable", auth="bearer",
        params=("order_sn", "currency", "limit", "offset"),
        whitelist_source="measured",
        max_limit=100,
        notes=("返回顶层 kind=payable", "实测 limit 上限 100（101 返回 400 分页参数越界）"),
    ),
    ERPContract(
        key="ad_traffic", index=23, name="广告事实", category="广告",
        description="关键词/搜索词/广告位三维度漏斗与 ACOS/ROAS（_cents 为整分权威字段）",
        method="GET", path="/api/v1/ad-traffic", auth="bearer",
        params=("dimension", "date_from", "date_to", "campaign_id", "sku", "limit", "offset"),
        whitelist_source="measured",
        notes=("dimension 枚举：keywords / search-terms / placement", "实测仅 attribution_window_days=7", "汇总须先加金额再相除，禁止行均值"),
    ),
    ERPContract(
        key="ad_report", index=24, name="广告汇总报表", category="广告",
        description="广告花费/销售额/整体 ACOS/ROAS 汇总展示（无必填参数）",
        method="GET", path="/api/v1/ad-report", auth="bearer",
        paginated=False,
        params=("date_from", "date_to", "kind", "granularity", "store_name"),
        whitelist_source="measured",
        notes=("裸调用 200，全量 source_count=22333", "granularity 枚举：day / week / month", "metrics 为展示型字符串，不可作为计算输入；计算取 ad_traffic._cents"),
    ),
    ERPContract(
        key="sales_returns", index=25, name="退货单（RMA）", category="客服",
        description="RMA 各阶段状态、检验与退款视图",
        method="GET", path="/api/v1/sales-returns", auth="bearer",
        params=("state", "order_id", "limit", "offset"),
        whitelist_source="measured",
        notes=("state 实测枚举：draft / authorized / received / refunded / cancelled", "退款与库存回补分离；缺 quality_list 不判质量问题"),
    ),
    ERPContract(
        key="inventory_aging", index=26, name="库存账龄分桶", category="库存",
        description="批次级库龄与分桶汇总；1297/1382 批「待核对」",
        method="GET", path="/api/v1/inventory-aging", auth="bearer",
        params=("sku", "bucket", "limit", "offset"),
        whitelist_source="measured",
        max_limit=100,
        notes=(
            "bucket 枚举：0–30 / 31–60 / 61–90 / 91–180 / 181–365 / >365 / 待核对",
            "age_days=null 标未知，不得按 0 天处理",
            "实测服务端 limit 上限 100（limit=200 返回 400 分页参数越界），分页用 offset 翻页",
        ),
    ),
    ERPContract(
        key="customer_voice", index=27, name="客户声音（商品评论/卖家反馈）", category="客服",
        description="ERP product_reviews / seller_feedback，含评分、标题、正文、SKU、关联单号与处理历史",
        method="GET", path="/api/v1/customer-voice", auth="bearer",
        params=_CUSTOMER_VOICE_PARAMS,
        whitelist_source="measured",
        max_limit=100,
        notes=(
            "kind 枚举：reviews（默认）/ feedback；默认 visibility=active，不含 deleted",
            "实测 kind=reviews total≈7228；无 sku/keyword 筛选参数，需按商品主数据匹配后的 SKU 客户端过滤",
            "limit 上限 100（OpenAPI v5.1.0）",
        ),
    ),
    ERPContract(
        key="sales_policies", index=28, name="促销与订单规则版本", category="销售",
        description="促销活动（eligible_skus + 有效期）与订单规则版本；kind 必填",
        method="GET", path="/api/v1/sales-policies", auth="bearer",
        params=_SALES_POLICIES_PARAMS,
        whitelist_source="measured",
        max_limit=100,
        smoke_defaults=(("kind", "promotion"),),
        notes=(
            "kind 必填且枚举：promotion / rule（冒烟默认 promotion）",
            "实测 promotion 返回 definition.eligible_skus / valid_from / valid_to；用于 FR-019 活动日历",
            "history=1 须指定 policy_no；limit 上限 100",
        ),
    ),
    ERPContract(
        key="purchase_orders_create", index=29, name="创建采购单（写侧）", category="采购",
        description="写入采购单（仅写入明确列出的字段；未知或只读字段返回 400；不自动过账库存/结算）",
        method="POST", path="/api/v1/purchase-orders", auth="bearer", paginated=False,
        whitelist_source="openapi",
        write_fields=(
            "order_sn", "custom_order_sn", "supplier_id", "supplier_name", "warehouse_name",
            "order_time", "purchase_currency", "amount", "purchase_user", "planned_arrival",
            "tax_rate", "freight", "other_fee", "allocation_method", "logistics_provider",
            "tracking_no", "qc_type", "payment_plan", "source_plan_no", "remark", "item_list",
        ),
        write_item_fields=("sku", "product_name", "quantity", "price", "amount", "unit_price", "box_count"),
        notes=(
            "写侧接口：仅在 ERP_WRITE_SIDE_ENABLED=true 且凭据就绪时启用；默认仍走本地打桩",
            "幂等由调用方保证：写入前按 custom_order_sn / order_sn 查询既有单据，命中则复用不重复创建",
            "POST 不自动重试（避免重复建单），重试由上层幂等查询后决定",
        ),
    ),
    ERPContract(
        key="purchase_orders_void", index=30, name="作废采购单（写侧）", category="采购",
        description="作废无到货或入库的采购单；同一状态重复动作幂等；409 表示状态/关联校验失败",
        method="POST", path="/api/v1/workflows/purchase-orders/{id}/void", auth="bearer", paginated=False,
        whitelist_source="openapi",
        path_params=("id",),
        notes=("仅用于联调单据清理与误建单据作废；不会触发库存、付款或外部平台",),
    ),
)

BY_KEY: dict[str, ERPContract] = {c.key: c for c in _CONTRACTS}
# 同一路径可能同时有只读 GET 与写 POST（如 /api/v1/purchase-orders）：路径索引默认取只读契约
BY_PATH: dict[str, ERPContract] = {}
for _c in _CONTRACTS:
    if _c.path not in BY_PATH or _c.method == "GET":
        BY_PATH[_c.path] = _c
CONTRACTS: tuple[ERPContract, ...] = _CONTRACTS


def contracts_for_path(path: str) -> tuple[ERPContract, ...]:
    """返回该路径下的全部契约（只读 GET 与写 POST 可共存）。"""
    return tuple(c for c in _CONTRACTS if c.path == path)


def get_contract(key: str) -> ERPContract:
    try:
        return BY_KEY[key]
    except KeyError as exc:
        raise ERPValidationError(f"未知接口契约: {key}") from exc


def contract_for_path(path: str) -> ERPContract:
    try:
        return BY_PATH[path]
    except KeyError as exc:
        raise ERPValidationError(f"未登记的 ERP 路径: {path}") from exc


def listable_contracts() -> tuple[ERPContract, ...]:
    """可 GET 的只读接口（除认证与写接口外的 27 个）。"""
    return tuple(c for c in _CONTRACTS if c.method == "GET")
