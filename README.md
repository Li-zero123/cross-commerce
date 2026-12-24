# 跨境电商 Agent 平台（红框 7 Agent 首期）

Phase 1 已完成：Streamlit 工作台骨架 + 26 个 ERP 接口只读适配层 + 领域端口/金样仓储 + 一致性快照缓存 + 测试与真实只读冒烟。
Phase 2 已完成：确定性规则引擎（补货/供应商/利润与汇率/对账/广告/退货/知识引用）+ 控制面（风险分级/自治矩阵/策略版本/审批状态机/动作账本/RBAC）+ 16 项金样自检。
Phase 3 第一批（自动补货）已完成：端到端编排、演示/真实 ERP/离线金样三数据源、本地草稿与审批检查点、动作账本与确定性解释，Streamlit 页面已上线。

- 业务基准：`docs/00_跨境电商 Agent 平台需求规格说明书.md`（V1.2）
- 补货指标口径：`docs/02_replenishment_decision_parameters.md`
- 开发流程计划书：`output/20261223_agent_plan/stage3/跨境电商Agent平台开发流程计划书.docx`
- 9 个补齐接口契约：`docs/ERP接口契约补齐_9接口.md`
- 源 `docs/ERP接口测试记录.xlsx` **只读，未修改**

## 已冻结的决策

| 决策 | 结论 |
|---|---|
| 销量预测 | 确定性基线（7d/30d 移动平均 + 区间假设），不训练机器学习模型 |
| 技术栈 | Python 3.11+ / Streamlit；确定性计算为独立纯 Python 模块 |
| ERP 契约 | 26 个接口全部实测可用（方案 A）；`ad-report` 无必填参数，裸调用 200 |
| 写侧 | **不启用**：代码中不存在采购写接口，只做本地草稿 + 审批单 + `custom_order_sn` 幂等键占位 |
| 工期/团队规模 | 不作为约束，按相对阶段推进 |

## 目录结构

```
src/
  config.py                 环境变量配置（凭据 repr=False，不落日志）
  logging_utils.py          脱敏 scrub + 日志配置
  domain/
    errors.py               领域错误层级（ERP 错误/缺数据/幂等冲突）
    money.py                Decimal 定点数、分币整数、零分母返回 None
    models.py               ERPPage / Snapshot / DraftReceipt
    ports.py                ERPPort / 各 Repository / LLMPort 协议
  adapters/
    erp_contracts.py        26 接口契约表（路径/白名单/分页/冒烟参数）
    erp_client.py           token 获取与刷新、Bearer、白名单、重试、错误封套、TLS
    erp_adapter.py          ERPPort 实现：query / iter_items / query_raw / probe_all
    llm_stub.py             LLM 未配置时的显式降级占位
  agents/
    replenishment_inputs.py 演示金样 / 真实 ERP / 离线金样三输入构造（口径对齐参数说明）
    replenishment.py        自动补货 Agent 编排：停止短路、审批、检查点、账本、解释
  repositories/
    memory.py               金样 JSON 仓储 + 草稿仓储（同键同内容幂等）
    snapshot.py             TTLCache、SnapshotStore、capture_erp_snapshot
  control/
    policy.py               风险分级（金额档位）、自治矩阵、策略版本注册/回滚/跨版本复算
    approvals.py            审批状态机（DRAFT→PENDING→APPROVED→EXECUTED，可 REJECTED）
    ledger.py               动作账本（盖章 policy_version）与审计聚合
    rbac.py                 planner / buyer / viewer 权限
  rules/
    replenishment.py        补货公式、8 类停止条件、有效在途抵扣、审批路由
    suppliers.py            合规过滤 + 加权评分（40/30/20/10）+ 推荐理由
    profit.py               利润桥、汇率校验、历史订单汇率、多 SKU 合计、敏感性分析
    reconciliation.py       对账匹配键、行膨胀、符号语义、缺费率版本、差异排序
    ads.py                  漏斗指标、按币种×归因窗口加权聚合、预算上限
    after_sales.py          退货率与低样本保护
    knowledge.py            规则适用性、冲突处理、引用支持性核验
    golden.py               16 项验收金样自检（离线）
  interface/
    streamlit_app.py        工作台：系统自检/接口探测/契约台账 + 规则金样自检 + 自动补货 Agent + 6 Agent 骨架页
data/golden/                只读金样示例数据
scripts/smoke_erp.py        26 接口真实只读冒烟
tests/                      pytest 单元/契约/界面测试（离线）
```

## 环境准备

```bash
python -m pip install -r requirements.txt
cp .env.example .env
```

在 `.env` 中填写（`.env` 已被 `.gitignore` 忽略，禁止提交）：

```ini
ERP_APP_ID=your_erp_admin_user
ERP_APP_SECRET=your_erp_admin_password
ERP_VERIFY_SSL=false   # 仅测试环境：模拟 ERP 使用自签名证书；生产必须 true
ERP_BUDGET_CNY=10000   # 自动补货预算上限（超预算即停，不擅自减量）
ERP_DEMO_AS_OF=2026-03-31
ERP_DEMO_SKU=TEE-RD-S
```

凭据只从环境变量/.env 读取，不写入代码、文档或日志。

## 运行工作台

```bash
streamlit run src/interface/streamlit_app.py
```

- 「系统状态与接口探测」页：脱敏配置、ERP 连接自检（health / 认证 / me）、25 个只读 GET 接口真实探测、26 接口契约台账、缓存与快照状态。
- 「规则引擎金样自检」页：离线运行 16 项 ACC 金样（补货/供应商/利润桥/汇率/多 SKU/敏感性/广告漏斗与加权/退货率/引用核验/零分母/控制面）。
- 「自动补货 Agent」页（Phase 3 已上线）：三种数据源（演示 SKU `TEE-RD-S @ 2026-03-31` / 真实 ERP 只读 GET / 离线金样 JSON），展示决策计算链、库存事实、Pipeline 步骤、供应商评分、采购草稿与审批单、到货跟踪、账本与解释；支持审批/驳回与 resume 检查点恢复（仅本地回执，不写 ERP）。
- 其余 6 个 Agent 页面为骨架：展示目标、依赖契约与参数表单，提交按钮禁用，编排逻辑在后续批次启用。

## 测试与冒烟

```bash
python -m pytest                      # 146 tests（离线，含 Streamlit AppTest 渲染与审批流）
python scripts/smoke_erp.py --json-out output/phase1_smoke_erp_report.json
```

最新实测结果：

- `pytest`：146 passed（Phase 1 契约/客户端/仓储 + Phase 2 规则/控制面/金样 + Phase 3 自动补货编排 + Streamlit 页面）
- 金样自检：**16/16 PASS**（ACC-011/012/013/017/026/028/029/030/032/033/034/037/038/042/043/045）
- 演示 SKU 勾稽：`daily_avg=4`、`target_qty=136`、`target_arrival_date=2026-04-20`、`net_gap=51`、`suggested_qty=72`、`cargo_value=2808.00`、`approval_route=auto`；库存事实 `on_hand=15 / fba=70 / reserved=90 / unavailable=114`（与 `docs/02_replenishment_decision_parameters.md` §三一致）
- 冒烟：**26/26 PASSED**（认证 1 + 只读 GET 25；含 `ad-report` 裸调用 200）
- 仅调用 `POST /api/auth-server/oauth/access-token` 与只读 GET；未调用任何采购写接口

## Phase 2 规则与控制面要点

| 领域 | 实现 | 关键口径 |
|---|---|---|
| 补货 | `rules/replenishment.py` | 最长窗口日均 → 目标库存 → 净缺口 → `ceil(max(缺口,MOQ)/箱规)×箱规`；ACC-011：230→240；审批路由按货值金额 |
| 停止条件 | 同上 + `rules/suppliers.py` | 规格明文 6 类（missing_sales / negative_inventory / invalid_carton / budget_conflict / idempotency_conflict / no_compliant_supplier）+ 2 类数据守卫（missing_inventory 不臆造 0 / invalid_rule 交期·安全天数·MOQ·成本缺失非法）＝ 8 类金样 |
| 在途抵扣 | `effective_in_transit` | 按货件号去重；仅 confirmed；预计可售日 ≤ 目标到仓日 |
| 供应商 | `rules/suppliers.py` | compliance≠ok 硬过滤；价格 40/交期 30/质量 20/MOQ 10；最优者 100 其余按比例；质量备注 100→60；ACC-013 推荐 SUP-B（88.41 分，点明缺货风险取舍） |
| 利润桥 | `rules/profit.py` | ACC-028：净销售 850、贡献利润 300、贡献率 35.29%；缺成本 → INCOMPLETE 不按 0；净销售≤0 → 比率 null |
| 汇率 | 同上 | 1 USD = rate CNY；缺 fx_source/fx_date/无效汇率即停；1400 CNY ÷ 7 = 200.00；历史订单只用保存证据，不用未来配置 |
| 多 SKU | `aggregate_sku_contribution` | ACC-030：A(100/10)+B(1000/900)=910/1100=82.73%，行均值 50%；不同币种不合并 |
| 敏感性 | `run_sensitivity` | 退款/广告/成本各 +50 → 利润 300→250；责任动作与负责人不同 |
| 对账 | `rules/reconciliation.py` | 匹配键 订单号+交易类型+币种+周期；多笔结算聚合并标行膨胀；收/扣符号未知先待核对；缺费率版本只标差异不认定平台错误；先金额影响再可行动性排序 |
| 广告 | `rules/ads.py` | ACC-033：CTR 2%、CPC 0.50、CVR 10%、ACOS 12.5%、ROAS 8；ACC-034：合计 ACOS 14.71% 非行均值 31.25%；7/14 天与 USD/CNY 分组，缺窗口/币种阻断；零分母 null |
| 退货 | `rules/after_sales.py` | ACC-037：甲 10/200=5%、乙 10/20=50% 低样本（默认履约<50 可配置）、丙 10/未知=未知不补 0 |
| 知识规则 | `rules/knowledge.py` | published+生效+范围匹配+版本来源可核验才可用；draft/withdrawn 过滤，缺 status/metadata → needs_review；同主题冲突停止自动建议；引用须来自 hits 的 source/section 且原文支持结论类型 |
| 控制面 | `control/*` | 金额档位 <1万 auto / ≤50万 approval（采购经理）/ >50万 multi（采购经理+财务+负责人）；付款始终 deny、只读始终 auto、采购单不可撤销必然审批；辅助档写操作全 deny；策略版本可回滚跨版本复算并盖章账本；审批越权/跳步抛异常；RBAC planner=run+resume、buyer=run、viewer=只读 |

## 只读与口径纪律

1. 严格参数白名单：未知参数本地直接拒绝，不发请求；`limit` 1–200（`supplier-quotes` 实测上限 100）、`offset >= 0`。
2. `ad-report` 无必填参数，不接受 `limit`；`metrics` 是展示型字符串，计算取 `ad-traffic._cents`。
3. 汇率证据 `evidence_status=missing` / `rate=null` → 缺汇率即停；不得用 `/exchange-rates` 回填历史订单。
4. 金额统一 Decimal；零分母返回 `None`（null），不返回 0% 或无穷大。
5. `inventory-aging` 的「待核对」/ `age_days=null` 标未知，不按 0 天计入滞销结论。
6. 广告汇总先加金额再相除，禁止行均值；实测仅 7 天归因。
7. 写侧不启用：`ERPAdapter` 与 `ERPClient` 均无写接口方法；`DraftRepository` 仅内存态。

## Phase 1 验收对照

| 计划书任务 | 状态 |
|---|---|
| 初始化 Streamlit 工程（UI 层、纯 Python 业务层、配置、环境变量、脱敏日志） | 完成 |
| ERP 客户端：token 刷新、Bearer、分页（上限 200）、白名单、条件下推、TLS、错误封套、重试 | 完成 |
| 领域端口与金样仓储（Sales/Inventory/InTransit/Rule/Draft/Supplier/ERP/LLM 占位） | 完成 |
| 一致性快照与缓存（ERP 查询 TTL + 选品 6h TTL） | 完成 |
| 26 接口空参数/最小参数只读冒烟 | 26/26 通过 |

## Phase 3 第一批：自动补货 Agent（FR-019 ~ FR-041）

| 环节 | 实现 | 关键口径 |
|---|---|---|
| 输入构造 | `agents/replenishment_inputs.py` | 演示金样（严格复现参数说明 §三 TEE-RD-S @ 2026-03-31）、真实 ERP（条件下推 `/sales-orders`，`/shipments` 无 SKU 粒度数量时保守不抵扣）、离线金样 JSON |
| 决策与库存事实 | `agents/replenishment.py` + `rules/replenishment.py` | 决策计算链 9 字段 + 库存事实 4 字段；`status` 输出 `ok`/`stop`；`approval_route` 按金额档位；净缺口只扣可售 `on_hand + fba + 有效在途` |
| 停止短路 | 同上 | 8 类停止码命中即 `STOPPED`、落检查点与账本，不建草稿、不擅自减量 |
| 供应商 | `rules/suppliers.py` | 合规硬过滤 + 40/30/20/10 加权；无合规供应商即 `no_compliant_supplier` |
| 采购草稿与幂等 | `MemoryDraftRepository` | 同幂等键同内容返回同一回执，重复运行复用既有草稿与审批单；同键换数量 → `idempotency_conflict` |
| 审批与检查点 | `ApprovalMachine` + `CheckpointStore` | `PENDING_APPROVAL` → `APPROVED` → `resume`（仅 `LOCAL-DRAFT-ONLY` 本地回执，未写 ERP）；多级审批需全体成员批准；`buyer` 不可 resume |
| 解释与账本 | `explain_run` + `ActionLedger` | 确定性拼装只解释不演算；每条账本盖章 `policy_version`、审批引用、幂等键 |

## 已知限制与下一步

- 自动补货在真实 ERP 下以 `/sales-orders` 30 天窗口下推聚合销量；`/shipments` 无 SKU 过滤与 SKU 粒度数量，默认保守不抵扣（可在 `build_erp_inputs(include_shipments=True)` 显式开启扫描）。当前 ERP 历史日期无有效报价时会诚实停止于 `no_compliant_supplier`。
- 低样本默认阈值 50 件为可配置保护值（规格未给固定数值）；引用核验基于确定性表述规则（可申请/已批准/已退款/保证到账），不替代语义模型。
- LLM 适配器为占位（未配置时显式降级）；选品外部数据源在后续批次接入。
- 金样仓储仅含少量示例数据；草稿、审批单与检查点均为内存态，重启清空（无数据库持久化，符合当前版本范围）。
- Git 已初始化并推送至 `https://github.com/Li-zero123/cross-commerce.git`；CI 尚未初始化。
- 下一步 Phase 3 后续批次（财务对账 / 广告经营 / 智能售后 / 选品分析 / 库存优化 / 销量预测）与 Phase 4 工作台完整版。
