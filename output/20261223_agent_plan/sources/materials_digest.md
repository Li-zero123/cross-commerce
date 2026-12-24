# 资料要点摘要（materials_digest）

## 1. docs/00_跨境电商 Agent 平台需求规格说明书.md（V1.2，评审版，2026-12-14 更新）
- 范围（§2.2、§6、§18）：定义业务目标、用户需求、功能需求、业务规则、非功能需求、异常处理、验收标准；不定义技术架构、编程语言、数据库选型、中间件、算法实现、部署方案（由《系统技术设计说明书》负责）。
- 五个并列模块（§3.2）：选品调研 Agent、供应链计划 Agent、利润与对账 Agent、广告与经营 Agent、客服/退货/合规知识 Agent；闭环为「选品 → 补货 → 采购 → 经营分析 → 售后合规」。
- 平台定位与边界（§3.2、§16）：关键决策点保留 Human-in-the-loop；不执行真实支付、不自动修改广告竞价/预算/否定词；数据为估算/代理指标/教学口径；写操作只生成草稿，不擅自执行。
- 当前版本不包含（§6.2、§18）：用户账号体系与登录鉴权、真实 ERP/Doris 数据源对接、真实支付、需求预测（机器学习模型）、真实数据库持久化、真实广告账户自动调参/直连、真实财务系统/银行流水、真实知识库线上发布、定时任务与批量调研、供应商谈判与合同管理、多租户隔离。
- 功能需求编号：FR-001~FR-018（选品调研）、FR-019~FR-041（供应链计划）、FR-042~FR-056（利润与对账）、FR-057~FR-072（广告与经营）、FR-073~FR-091（客服退货合规）；V2 规划 FR-092~FR-095（§20，不纳入当前版本验收）。
- 关键业务规则（§9）：补货公式、停止条件、风险分级审批（<1万 auto / 1万–50万 approval / >50万 multi_approval）、审批状态机、自治矩阵、幂等规则、利润桥与汇率（1 USD = rate CNY，缺汇率即停）、定点数精度、对账匹配键（订单号+交易类型+币种+周期）、广告加权聚合（先加金额再相除、零分母返回 null、7/14 天归因与币种分开）、退货口径 RET-001/002/003、知识规则 BR-007、客服承诺与提示注入防护。
- 关键验收数值（§17）：净缺口 230 → 建议补货 240（ACC-011）；供应商推荐 SUP-B（ACC-013）；ERP PO-2026-0001（ACC-015）；利润桥 1000−50−100=850 净销售、贡献利润 300、贡献率 35.29%（ACC-028）；1400 CNY ÷ 7 = 200 USD（ACC-029）；多 SKU 合计 82.73%（ACC-030）；广告 CTR 2%、CPC 0.5、CVR 10%、ACOS 12.5%、ROAS 8（ACC-033）；两行合计 ACOS 14.71% 而非 31.25%（ACC-034）；退货率甲 5%/乙 50%/丙未知（ACC-037）。
- 客服交互方式（§8.5 后说明）：第一阶段人工辅助交互，客服人员从亚马逊 Seller Central 复制买家问题粘贴至自建工作台，审核草稿后复制回消息中心。
- 接口需求（§15）：列出 /api/v1/sales-report、/api/v1/exchange-rates/history、/api/v1/ad-traffic、/data-lab/knowledge/search 等接口及 X-API-Key 约束；健康检查要求供应链金样回归 69 个测试全绿（§15.2）。
- 优先级（§19）：P0/P1/P2 分层；P0 覆盖意图识别与路由、9 阶段 Pipeline、补货计算与停止条件、控制面、采购执行、利润桥与对账、广告漏斗与阻断、RMA/退货率/规则适用性/引用核验/提示注入防护。

## 2. docs/ERP接口测试记录.xlsx（只读，未修改）
- 6 个 sheet：说明（A1:B12）、接口说明（A1:B204，17 个接口每个 12 行）、接口总览（A1:G28，序号 1–26）、参数说明（A1:H254，252 条）、返回字段说明（A1:E323，321 条）、实测样例（A1:F10，8 条）。
- 全局约定（说明 sheet）：模拟 ERP（领星式），OpenAPI 3.0.3，v5.1.0，schema_version=5；Base URL `https://47.107.76.124/lingxing-erp`；认证 `POST /api/auth-server/oauth/access-token {appId, appSecret}` → `Authorization: Bearer <token>`，expires_in=7200；测试账号 admin（超级管理员，tenant_id=1），账号密码 admin/admin 由用户提供；实测日期 2026-12-11；通用分页 limit/offset + items[]/total/pages；错误封套 ObservedLocalErrorEnvelope，越权 403 scope_denied。
- 实测结论原样：`以下 17 个接口均实测通过（HTTP 200），返回真实数据（非mock）。sales-orders 约 115 万单。`；`采购写接口(create/submit/place-order)本次未执行，避免在共享ERP产生真实单据；如需写侧测试需另行确认。`
- 关键差异：接口总览列出 26 条，但仅 #1–#17 有完整参数/字段/实测样例；#18–#26（exchange-rates、exchange-rates/history、commercial-invoices、accounts-receivable、accounts-payable、ad-traffic、ad-report、sales-returns、inventory-aging）仅在总览出现，无参数、无返回字段、无实测状态与样例。
- 实测数据量：/inventory local=521、fba=390；/stock/balances 1382；/stock/transfers 371；/products 516；/suppliers 26；/supplier-quotes 852；/replenishment 799；/sales-orders 1,154,496；/shipments 1150；/purchase-orders 1563；/approvals 2166；/audit-logs 11232；/sales-report 与 /dashboard 返回聚合数据。
- 供应链上下文映射（实测样例 sheet）：on_hand=quantity、reserved=quantity−available；unavailable=defective+unavailable_other；供应商报价取最新 version + enabled；按 item_list.quantity + order_time 聚合 7d/30d 销量；/replenishment 的 suggested_qty 仅作口径对比；/purchase-orders.custom_order_sn 可作幂等键。

## 3. docs/01_电商项目指导（第1部分）.pdf（15 页，第 15 页含红框截图）
- 第 1 页：项目锻炼陌生业务/行业理解、独立开发、代码托管与 CI/CD 工程化落地。
- 第 2–11 页：CRM/ERP 概念；ERP 数据通过 ETL（Extract/Transform/Load，或 ELT）进入数据仓库，依靠业务主键/业务编码/数仓维度键关联，可能沿用业务编码或使用数仓内部键并保留原始编号追溯；ERP 管日常业务、DW 整合分析历史数据、BI 展示报表；统一统计口径；并非所有企业都需要独立数仓；ERP 与数仓通常非实时强绑定。
- 第 11 页作业：提供 24 个甲方 ERP 接口，`https://47.107.76.124/lingxing-erp/`，`admin/admin`，用 Apifox/Postman 测试并理解返回数据。
- 第 12–14 页：跨境电商概念与涉及系统（电商平台、ERP、CRM、DW、跨境支付、物流管理）；WMS、OMS、MOQ 术语。
- 第 14–15 页：企业级 Agent 商业化落地场景；第 15 页「7.1 值得商业化的是」列出排名 1–6；下方嵌入红框表格列出 11 个 Agent 及商业价值/核心价值，红框标出 7 个：1 自动补货 Agent、2 库存优化 Agent、3 选品分析 Agent、4 广告经营 Agent、5 财务对账 Agent、7 智能售后 Agent、9 销量预测 Agent；并注明「这里的星级代表商业化潜力，不代表技术实现难度或市场收益保证。」

## 4. 用户截图 Clipboard_Screenshot.png
- 与 PDF 第 15 页红框表格一致；红框 7 项如上，未标红框的 4 项为 6 价格优化、8 活动运营、10 发票税务、11 应收应付。
