# 跨境电商 Agent 平台（3 Agent 首期）

Phase 1 已完成：Streamlit 工作台骨架 + 28 个 ERP 接口只读适配层（OpenAPI v5.1.0 只读 GET 子集）+ 领域端口/金样仓储 + 一致性快照缓存 + 测试与真实只读冒烟。
Phase 2 已完成：确定性规则引擎（补货/供应商/利润与汇率/对账/广告/退货/知识引用）+ 控制面（风险分级/自治矩阵/策略版本/审批状态机/动作账本/RBAC）+ 16 项金样自检。
Phase 3 第一批（自动补货）已完成：端到端编排、真实 ERP 只读 GET / 本地 ERP 快照（离线）两数据源（页面已移除演示 SKU 与离线金样入口）、本地草稿与审批检查点、动作账本与确定性解释，Streamlit 页面已上线。
Phase 3 第二批（选品分析）已完成：按《01_选品调研九步流程业务说明.md》对齐九个步骤（Amazon 搜索/商品详情/搜索建议、Google Trends、1688 频道页均为真实只读抓取），评论分析接入主商品星级分布与 Customers say 摘要，五维评分与报告关键假设齐全，Streamlit 页面已上线。
Phase 3 第三批（智能供应链补齐）已完成：销量预测（确定性 7d/30d 基线 + 区间 + 置信度 + 疑似断货/促销峰值标注）、库存优化（结构拆解/账龄分桶[待核对单列]/周转与可售天数/滞销资金占用/只建议需人工确认）、审计看板与策略版本（多维过滤聚合、登记/激活/回滚/跨版本复算）、账本/草稿/检查点 JSON 持久化（data/state，重启可恢复审批与续跑）。
Phase 3 第四批（选品分析补齐）已完成：意图识别（11 类，规则优先 + LLM 仅辅助歧义问句，失败回退规则）与意图路由（完整调研/单工具/通用问答，单工具失败降级问答）、通用问答（LLM 可用时由 LLM 回答，否则内置知识库降级并标注来源）、CLI（`python -m src.interface.cli`，/help /tools /clear /cache /history /exit）、Web 智能助手页签 + 实时阶段状态 + 图表（竞品价格、评论星级/情感、五维得分），以及 LLM 适配器（OpenAI 兼容 + Anthropic）与 FR-018 配置项。
Phase 3 第五批（智能供应链闭环）已完成：修复 resume 幂等/接通审批单 EXECUTED/执行后重跑不回退状态；审批动作入账与审批角色鉴权（approver 角色分离）；策略版本注册表持久化（data/state/policies.json）与策略变更审计；活动日历数据源（data/activities/promotions.json）按活动窗口剔除活动峰值；采购单 PO 对象（FR-027）、写回权威校验与本地打桩回执（FR-028，写侧未启用）、PO 状态流转（FR-029）、FAILED 短路（FR-034）、resume 写回+审批执行+到货跟踪（FR-035/037，支持只读 /purchase-orders 实绩确认）。
Phase 3 第六批（财务对账 Agent）已完成：四类口径与扣费范围表、订单 `economics` 利润桥（广告前口径、缺汇率/缺成本/缺经济快照不按 0）、报表口径穿透（`/sales-report?kind=profit` 与订单明细复算逐项一致）、单因素敏感性、结算对账（订单 gross vs 应收 due_amount，差异方向 / 未匹配两方向 / 一单多条 / 退款单分流 / 收款核验待核实）、确定性解释与 LLM 因果词护栏、口径版本化运行记录与月末回刷对比（data/state/finance_runs）；Streamlit 四页签上线（FR-042 ~ FR-056）。
Phase 4（工作台完整版）已完成：范围收敛为 3 Agent（移除广告经营 / 智能售后客服页面，规则层通用模块保留用于金样）；新增工作台首页（Agent 卡片、快捷任务入口、待审批预览、最近运行）与跨 Agent 运行索引（data/state/runs/，补货检查点 / 选品调研 / 财务利润桥与对账自动写入，run_id 幂等更新）；新增审批中心（集中列出采购单审批单、approver 鉴权批准/驳回、planner 触发 resume 权威校验 + 写 PO（写侧关闭时本地打桩 `erp_written=False`，开启时真实写入 ERP 并显示 ERP 单据号）+ 到货跟踪）；新增全局审计（3 Agent 运行记录 + 动作账本多维过滤聚合）与统一 JSON 导出（运行索引 / 补货摘要 / 财务记录 / 动作账本，财务与选品页支持单次结果导出）；GitHub Actions 离线 CI（pytest + 金样自检）。
只读数据补齐（2026-12-26，依据 `docs/ERP-OpenAPI.yaml` v5.1.0，全部只读 GET；未启用任何写接口）：
- 财务对账：`/commercial-invoices?source_resource=sales-orders&source_id=<订单ID>` 逐单匹配商业发票（仅 confirmed 有效，draft/void 不计有效；金额/币种/未登记/查询失败分型，发票一致不替代应收与收款核对）；
- 选品分析：评论优先取 ERP `/customer-voice?kind=reviews`（按关键词匹配商品 SKU 后客户端过滤，无匹配回退公开评论抓取/摘要口径）；供应商阶段补充 ERP `/supplier-quotes`（报价/币种/起订量/起订金额/交期/有效期/版本/状态，保留原币种）；
- 智能供应链：活动日历合并 ERP `/sales-policies?kind=promotion` 促销窗口（`eligible_skus` + `valid_from/valid_to`），与本地活动日历去重合并并在证据中分别标注来源；`/sales-policies` 与 `/customer-voice` 新登记为契约 #27/#28。

工程健壮性补齐（2026-12-26）：
- 状态目录保留上限：`STATE_RETENTION_MAX_ITEMS`（默认 100，0=不限）；启动时自动把超限的旧 runs / checkpoints / finance_runs / drafts 归档到 `data/state/_archive/<类别>/`（不删除；未决/未完成检查点及其草稿受保护；账本与策略不动），并提供 `python scripts/prune_state.py [--stats|--dry-run|--max-items N]`；
- 轻量可观测性：`src/observability.py` 记录 ERP / LLM / Agent 运行耗时与失败状态到 `data/state/metrics.jsonl`，系统状态页展示聚合表（调用次数 / 失败率 / 平均与最大耗时）；不记请求体/响应体/凭据；
- 边界测试补充：并发草稿写入幂等与冲突、状态重启恢复（检查点/草稿/策略/账本/幂等复用）、长列表分页截断（max_pages 与契约 limit 上限）、大金额 Decimal 精度；
- 页面继续精简：财务页折叠分析范围参数 / 利润桥明细 / 未匹配明细；选品页折叠九步执行状态表与助手内报告（功能与控件 key 不变）。

- 写侧联调（2026-12-26，`scripts/erp_write_smoke.py`）：按 OpenAPI v5.1.0 真实写入 `POST /api/v1/purchase-orders` 成功（单据 `PO-LINK-20261226083203`，状态「待提交」，明细含 sku/数量/单价/金额），回读字段一致，同键重写命中幂等（未重复建单），随后 `POST /api/v1/workflows/purchase-orders/{id}/void` 作废清理成功；写侧默认关闭（`ERP_WRITE_SIDE_ENABLED=false`），开启后审批通过的 PO 才真实写入并把运行状态置为 `EXECUTED`。
- ERP 可跑通样本扩充（2026-12-26）：`scripts/scan_replenishable_skus.py` 按补货口径扫描 ERP，2026-03-31 观察日下有 **10 个 SKU 数据完整**（JKT-OL-M / JKT-NV-S / JKT-RD-S / JKT-RD-XL / TEE-IV-S / TEE-RD-S / SKT-BK-XL / DRS-BK-S / DRS-RD-XS / PNT-RD-XL），已批量拉成纯 ERP 本地快照（`scripts/pull_replenishable_snapshots.py`），本地可用样本由 4 份增至 13 份，全部离线可跑通补货决策。
- 选品数据源建议见 `docs/06_选品数据源建议.md`（合规优先：官方 API/合规聚合服务/ERP 自家数据；不建议代理指纹类绕过方案）。

- 业务基准：`docs/00_跨境电商 Agent 平台需求规格说明书.md`（V1.2）；实现现状与增量差异见 `docs/05_实现现状与增量说明.md`
- 补货指标口径：`docs/02_replenishment_decision_parameters.md`
- 选品九步业务口径：`docs/01_选品调研九步流程业务说明.md`；原爬虫/趋势 Demo 保留在 `docs/爬虫/`（只读，未修改）
- 财务对账口径与实测记录：`docs/04_finance_recon_design.md`（参考外部 `03_profit_recon_erp_mapping.md` 的利润与对账 ERP 字段映射）
- 开发流程计划书：`output/20261223_agent_plan/stage3/跨境电商Agent平台开发流程计划书.docx`
- 9 个补齐接口契约：`docs/ERP接口契约补齐_9接口.md`
- 源 `docs/ERP接口测试记录.xlsx` **只读，未修改**

## 已冻结的决策

| 决策 | 结论 |
|---|---|
| 销量预测 | 确定性基线（7d/30d 移动平均 + 区间假设），不训练机器学习模型 |
| 技术栈 | Python 3.11+ / Streamlit；确定性计算为独立纯 Python 模块 |
| ERP 契约 | 28 个只读 GET 接口全部实测可用（含 2026-12-26 新增 `customer-voice` / `sales-policies` 与 `commercial-invoices` 逐单查询）；`ad-report` 无必填参数，裸调用 200 |
| 写侧 | **默认不启用，可按需授权开启**：部署级开关 `ERP_WRITE_SIDE_ENABLED=true` 且 ERP 凭据就绪时，审批通过的 PO 会真实写入 ERP（`POST /api/v1/purchase-orders`，写前按 `custom_order_sn`/`order_sn` 查询既有单据保证幂等，POST 不自动重试）；回执 `erp_written=True`、运行状态 `EXECUTED`，并记录 ERP 单据号；关闭时仍为本地打桩（`erp_written=False`）；**侧栏「ERP 写侧」另有会话级开关**（默认关闭，需凭据就绪，明确告知会产生不可撤销采购单），写入器按 `resume(..., purchase_writer=...)` 逐次传入、不改动共享 Agent 实例；联调脚本 `scripts/erp_write_smoke.py` 会创建并作废联调单据 |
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
    erp_contracts.py        28 接口契约表（路径/白名单/分页/冒烟参数；含 customer-voice、sales-policies 与 commercial-invoices 逐单查询参数）
    erp_client.py           token 获取与刷新、Bearer、白名单、重试、错误封套、TLS
    erp_adapter.py          ERPPort 实现：query / iter_items / query_raw / probe_all
    amazon_crawler.py       Amazon 搜索爬虫核心类（解析结果总数；从 docs/爬虫/ 拆出，无 UI 耦合）
    amazon_product.py       Amazon 商品详情爬虫（品牌/BSR/五点/图片/视频/A+/星级分布/Customers say/面包屑）
    amazon_autocomplete.py  Amazon 搜索建议爬虫（关键词研究）
    amazon_reviews.py       Amazon 公开评论页爬虫（FR-008 逐条评论尝试；登录/验证码/风控页不绕过，返回原因）
    erp_selection_data.py   选品 ERP 只读适配：customer-voice 评论（按商品 SKU 客户端过滤）与 supplier-quotes 报价
    supplier_1688.py        1688 频道页供应商爬虫（报价/起订量/供应商/商品链接）
    google_trends.py        Google Trends 核心类（从 docs/爬虫/google_trends_demo.py 拆出，无 UI 耦合）
    llm_client.py           LLM 适配器：OpenAI 兼容（DeepSeek/硅基流动等）+ Anthropic；缺 Key 显式不可用
    purchase_order_writer.py 采购单写回端口：LocalStubPurchaseOrderWriter（默认本地打桩）+ ErpPurchaseOrderWriter（真实写 ERP，写前幂等查询）
    erp_own_sales.py ERP 自家经营口径指标：按关键词匹配 SKU → 服务端月度聚合（销量趋势 + 各 SKU 订单数/贡献利润，供 Top 竞品排名复用同批请求）
    write_side.py 写侧口径统一来源（部署级开关 + 会话级开关、状态说明与回执文案）
    llm_stub.py             LLM 未配置时的显式降级占位
  agents/
    replenishment_inputs.py 演示金样 / 真实 ERP / 离线金样三输入构造（口径对齐参数说明）
    replenishment.py        智能供应链 Agent（自动补货）编排：停止短路、审批、检查点、账本、解释
    replenishment_codec.py  补货运行态/审批/草稿/供应商评分 JSON 编解码（检查点持久化）
    inventory_optimization.py 库存优化输入构造（真实 ERP / 金样）与执行
    product_research.py     选品九步 Pipeline 编排：数据源端口（含公开评论源）、6h 缓存、提前终止、显式降级、单工具执行、阶段进度回调与 stream_run() 阶段流式事件
    product_research_router.py 选品意图路由与通用问答：单工具失败降级问答、LLM/内置知识库、Markdown 输出
    run_index.py            跨 Agent 运行索引记录构造（运行摘要 / 状态标签 / 需关注判定）
    finance_inputs.py       财务对账输入构造：演示金样（SKU-A · 2026-01）与真实 ERP（订单+应收+历史汇率+退货单+逐单商业发票+报表口径）
    finance.py              财务对账编排：利润桥/对账分析、证据化解释、LLM 因果词护栏、口径版本化运行记录与月末回刷对比
  repositories/
    memory.py               金样 JSON 仓储 + 草稿仓储（同键同内容幂等，可选 JSON 持久化）
    state_store.py          本地状态持久化：账本 JSONL、草稿、检查点、策略、财务运行记录、跨 Agent 运行索引（data/state）；prune() 条数上限归档
    snapshot.py             TTLCache、SnapshotStore、capture_erp_snapshot
  observability.py          轻量可观测性：ERP/LLM/Agent 耗时与失败率指标（metrics.jsonl）+ 聚合
  control/
    policy.py               风险分级（金额档位）、自治矩阵、策略版本注册/回滚/跨版本复算
    approvals.py            审批状态机（DRAFT→PENDING→APPROVED→EXECUTED，可 REJECTED）
    ledger.py               动作账本（盖章 policy_version）与审计聚合
    rbac.py                 planner / buyer / viewer / approver 权限（审批角色分离）
  rules/
    replenishment.py        补货公式、8 类停止条件、有效在途抵扣、审批路由
    forecast.py             销量预测确定性基线（7d/30d 移动平均、趋势、区间、置信度、疑似异常）
    activities.py           活动日历数据源（本地 JSON + ERP sales-policies?kind=promotion 促销窗口；先合并去重，未覆盖疑似峰值仅提示）
    purchase_orders.py      采购单权威校验（FR-028：供应商须在主数据、数量 > 0，fail-closed）
    suppliers.py            合规过滤 + 加权评分（40/30/20/10）+ 推荐理由
    inventory_optimization.py 库存结构、账龄分桶、周转/可售天数、滞销、只建议需人工确认
    profit.py               利润桥、汇率校验、历史订单汇率、多 SKU 合计、敏感性分析（课堂口径）
    reconciliation.py       对账匹配键、行膨胀、符号语义、缺费率版本、差异排序（结算明细通用规则）
    finance_profit.py       四类口径与扣费范围表、订单 economics 利润桥、SKU 汇总（高精度累加）、报表口径穿透、敏感性
    settlement_recon.py     结算对账（订单 gross vs 应收 due_amount）、差异分类/排序、未匹配两方向、退款单核对、收款核验
    invoice_matching.py     商业发票逐单匹配（按订单 ID 查询；仅 confirmed 有效；金额/币种/草稿/作废/未登记/查询失败分型）
    ads.py                  漏斗指标、按币种×归因窗口加权聚合、预算上限
    after_sales.py          退货率与低样本保护
    knowledge.py            规则适用性、冲突处理、引用支持性核验
    intent.py               选品意图识别（FR-001）：11 类意图、关键词/站点/附加参数（含人民币成本、1688 预算/MOQ）抽取、11 个文档模拟问题、LLM 辅助与回退
    product_research.py     选品九步统计/利润规则表/类目树/关键词（含 FR-009 预设词兜底）/评论（逐条/摘要）词典/供应商/五维评分与理由/完整报告
    golden.py               20 项验收金样自检（离线）
  interface/
    streamlit_app.py        工作台：工作台首页 / 3 Agent 页面（智能供应链四页签、选品双页签、财务四页签）+ 审批中心 + 全局审计 + 规则金样自检 + 系统页
    workbench_pages.py      工作台统一页面：工作台首页、审批中心、全局审计与导出中心
    product_research_page.py 选品分析 Agent 页面：双页签（九步选品调研 / 智能助手），实时九步步骤条、分步图表、11 个模拟问题一键填入、按路由分型展示
    finance_page.py         财务对账 Agent 页面（口径与扣费范围 / SKU 利润桥 / 结算对账 / 月末回刷与历史）
    cli.py                  选品分析 CLI（FR-017）：/help /tools /clear /cache /history /exit，输出 Markdown
    amazon_crawler_demo.py  Amazon 搜索爬虫独立演示页（复用 src/adapters/amazon_crawler.py）
    google_trends_demo.py   Google Trends 独立演示页（复用 src/adapters/google_trends.py）
data/golden/                只读金样示例数据（含 inventory_aging.json 演示账龄批次）
data/activities/            活动日历数据源（promotions.json，默认空日历；APP_ACTIVITIES_FILE 可覆盖）
data/erp_snapshots/         ERP 补货/库存数据本地快照（scripts/pull_erp_snapshot.py 只读拉取；现有 13 份：10 份纯 ERP 可跑通样本 @2026-03-31 + 3 份显式标注本地演示补充的样本）
data/state/                 本地运行状态（账本 JSONL / 草稿 / 检查点 / policies.json / finance_runs/ / runs/ / metrics.jsonl / _archive/；已 gitignore，APP_STATE_DIR 可覆盖）
scripts/smoke_erp.py        28 接口真实只读冒烟
scripts/pull_erp_snapshot.py 从 ERP 只读拉取补货/库存所需数据集并保存为本地快照（--list 查看已有快照）
scripts/build_erp_samples.py 构建本地补货样本：只读拉取 + 显式声明的演示补充项（meta.supplements 留痕，--list 查看）
scripts/prune_state.py      按条数上限归档本地状态目录（--stats / --dry-run / --max-items，保护未决审批与草稿）
scripts/scan_replenishable_skus.py 扫描 ERP 中可完整跑通补货的 SKU（只读：销量/库存/规则/有效报价/供应商在用）
scripts/pull_replenishable_snapshots.py 批量把扫描出的可跑通 SKU 拉成本地快照（只读）
scripts/erp_write_smoke.py  真实 ERP 采购写回联调（创建 → 回读 → 幂等复用 → 作废清理）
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
# APP_STATE_DIR=D:/work/Crossr-E-commerce/data/state   # 可选：本地状态目录
# STATE_RETENTION_MAX_ITEMS=100   # 可选：每类状态文件保留条数上限（0=不限；超限启动时归档到 _archive）
# APP_ACTIVITIES_FILE=D:/work/Crossr-E-commerce/data/activities/promotions.json  # 可选：活动日历
DEFAULT_SITE=US            # 默认站点（US/UK/DE/JP/CA）
DEFAULT_CURRENCY=USD
# LLM（选品意图辅助/通用问答；不配置时问答走内置知识库降级）
# provider 留空自动推断：base_url/model 含 anthropic/claude → anthropic，否则 openai 兼容
LLM_PROVIDER=
LLM_API_KEY=
ANTHROPIC_API_KEY=
LLM_BASE_URL=
LLM_MODEL=
LLM_TIMEOUT_SECONDS=30
# 爬虫参数（读取自环境变量；不绕过目标平台反爬）
CRAWLER_TIMEOUT=30
CRAWLER_MAX_RETRIES=3
CRAWLER_DELAY=1.0
```

凭据只从环境变量/.env 读取，不写入代码、文档或日志。

## 运行工作台

```bash
streamlit run src/interface/streamlit_app.py
```

- 「工作台首页」页：3 个 Agent 卡片（运行记录数 / 需关注数 / 最近运行）与快捷任务入口、待审批预览、最近运行（跨 Agent 运行索引，落盘 `data/state/runs/`），支持下载全部运行索引 JSON。
- 「审批中心」页：集中列出智能供应链采购单审批单（待审批 / 已批准待执行 / 已执行 / 驳回 / 失败），`approver` 角色批准/驳回（其他角色被 PermissionDenied 拒绝）、`planner` 触发 resume（权威校验 → 写 PO（写侧关闭时本地打桩 `erp_written=False`，开启时真实写入 ERP）→ 审批单 EXECUTED → 到货跟踪）；已执行运行可按检查日期只读刷新到货状态，并可跳转到智能供应链页查看该次运行。
- 「全局审计」页：运行记录（3 Agent）按 Agent / 状态 / 关键字 / 时间 / 仅需关注过滤并计数聚合；动作账本按动作 / 风险 / 结果 / 对象 / 策略版本 / 时间过滤聚合；导出中心统一下载运行索引、补货运行摘要、财务运行记录、动作账本 JSON。
- 「系统状态与接口探测」页：脱敏配置、ERP 连接自检（health / 认证 / me）、27 个只读 GET 接口真实探测、28 接口契约台账、缓存与快照状态。
- 「规则引擎金样自检」页：离线运行 20 项 ACC 金样（补货/供应商/利润桥/汇率/多 SKU/敏感性/四类口径与扣费范围/结算对账差异表/缺汇率停止/缺明细不按 0/广告漏斗与加权/退货率/引用核验/零分母/控制面）。
- 「智能供应链 Agent」页（四个页签）：
  - 自动补货：数据源仅保留 **真实 ERP（只读 GET）** 与 **本地 ERP 快照（离线）**（快照模式按快照自带 SKU/观察日自动填充，不访问网络；默认快照 `TEE-RD-S @ 2026-03-31`；停止/失败横幅只在页面顶部展示一次）；「运行角色（RBAC）」与「自治档（策略矩阵）」收进「高级选项」并附用途说明（planner 可运行+续跑 / buyer 仅运行 / viewer 只读；assist 拒绝写操作、semi/autonomous 对不可撤销采购单均强制审批）；展示决策计算链、库存事实、活动峰值剔除证据、销量预测摘要、Pipeline 步骤、供应商评分、采购草稿与采购单 PO（状态/审批引用/写回回执）、审批单、到货跟踪、账本与解释；审批需选择审批角色（仅 `approver` 可批准/驳回，planner/buyer/viewer 被拒绝）且审批人须在审批链内，每次批准/驳回入账；批准后 resume 依次做权威校验 → 写 PO（写侧关闭时本地打桩 `erp_written=False`；开启时真实写入 ERP 并展示 ERP 单据号）→ 审批单 EXECUTED → 到货跟踪，失败则 FAILED 短路；已执行/已驳回/已失败后重复 resume 与同键重跑均幂等（不追加账本、不回退状态、不重复分配 PO 号）；可勾选「目标库存使用销量预测基线」（默认关闭，保持规格最长窗口口径）；真实 ERP 下可勾选「尝试在途扫描」；辅助档 assist 下写操作 deny 并短路，不生成草稿与审批单；另有「刷新到货状态（只读 /purchase-orders）」按钮按检查日期与 ERP 实绩确认 scheduled/arrived。
  - 销量预测：确定性 7d/30d 基线、趋势、区间、置信度、假设/限制、逐日序列疑似断货/促销峰值标注；样本不足返回未知/低置信；疑似促销峰值未被活动日历覆盖时在补货证据中计数提示（不自动剔除）。
  - 库存优化：库存结构（按仓库/本地-FBA）、账龄分桶（待核对/缺失单列，不计入滞销）、周转与可售天数（零分母未知）、滞销金额、补货/清库/调拨/账龄取证建议（全部需人工确认、不执行任何库存动作）、数据缺口与取证清单。
  - 审计看板：动作账本按动作/风险/结果/对象/策略版本/时间范围过滤与计数聚合；策略版本登记、激活/回滚与跨版本复算；策略版本注册表持久化到 `data/state/policies.json`，登记/激活/回滚自动写入账本（`action_type=policy_version`）。
- 「选品分析 Agent」页（两个页签，`src/interface/product_research_page.py`）：
  - 九步选品调研：输入区含示例填充（「使用示例：美国站宠物饮水机」）与主参数（关键词、站点、趋势范围、售价/成本/目标利润率、FBA 档位）；「按品类获取参考参数」实时采集 Amazon 搜索价格中位数与 1688 报价中位数回填并显示样本量/区间/样例标题（与 Pipeline 共用缓存，换关键词提示旧值失效，失败不覆盖原值）；高级参数含采集条数、详情抽样、**每个 ASIN 逐条评论抽样条数**、1688 报价上限/起订量、刷新缓存。点击运行经 `stream_run()` 逐阶段推送事件实时刷新九步步骤条（等待/运行中/完成/失败（显式降级）/触发终止/跳过）；完成后展示运行参数、流程状态/降级步骤数/综合总分/缓存命中、九步步骤表、分步详情（趋势曲线 + **ERP 自家经营口径趋势**（自家销量月度序列与方向，独立小节标注「不等同全市场需求趋势」，不参与五维评分与终止判定）、类目树、竞品表+价格图+评分–价格散点图+**ERP 自家经营口径 Top 竞品表**（自家同类 SKU 销量与贡献利润排名，独立小节标注「不等同全市场竞争格局」，不参与竞争维度评分）、评论星级/情感图+实际逐条评论表或回退口径提示（评论优先取 ERP `customer-voice` 匹配商品 SKU，无匹配回退公开评论/摘要；实际评论表含 SKU/平台列）、关键词表、利润明细与假设、1688 供应商表+**ERP supplier-quotes 已登记报价表**（含税单价/币种/起订量/起订金额/交期/有效期/版本/状态，保留原币种，状态统计显示有效/过期）+Alibaba 未接入说明、五维得分表含权重/得分/**评分理由**）、结论与证据表、完整 Markdown 报告（执行摘要/市场概览/趋势/**自家经营口径趋势小节**/类目/竞品/**自家经营口径 Top 竞品小节**/评论洞察/关键词策略/利润测算/供应商信息/综合评分与建议/关键假设/待补数据清单/下一步行动建议）与 MD/JSON 下载。
  - 智能助手（意图识别 / 单工具 / 通用问答）：内置文档 11 个模拟问题下拉选择 +「填入问题」一键填入；自然语言输入经规则优先识别 11 种意图（LLM 仅辅助歧义问句，失败回退规则）；显示意图/关键词/站点/路由/判定依据/原始抽取参数/**实际生效参数**（人民币成本按 7.1 折算为 USD、1688 预算与起订量过滤）；完整调研走九步 Pipeline 并同步到「九步选品调研」页签；单工具只执行对应阶段并复用 6 小时缓存、按阶段渲染图表/表格；无法识别或单工具失败按 FR-002 降级为通用问答；问答显示来源（LLM / 内置知识库 / 未命中能力指引）；含会话记录与「清空会话」。
- 独立演示页：`streamlit run src/interface/amazon_crawler_demo.py` 与 `streamlit run src/interface/google_trends_demo.py`。
- 「财务对账 Agent」页（四个页签）：
  - 口径与扣费范围：四类口径（订单额 / 净实收 / 贡献利润 / 结算额）定义、证据来源与使用边界；课堂基准与本次汇总的扣费范围表（已扣 / 已扣（合并）/ 未扣 / 未知）；差异与收款核验边界速查。
  - SKU 利润桥：演示金样（`SKU-A · 2026-01`，净销售 150 / 贡献利润 120（广告前）/ 贡献率 80% / 报表口径 MATCH）或真实 ERP（默认 `TEE-RD-XL @ 2025-12-01~07`，只读）；按 `economics` 逐单计算利润桥、贡献率（Σ金额加权，不用行均值）、逐单汇率证据与停止码、扣费范围表、逐单明细、未纳入/停止明细、报表口径穿透（`/sales-report?kind=profit` vs 订单复算，MATCH/DIFF/UNAVAILABLE）、单因素敏感性（退款/广告费/商品成本 +50，责任动作不同）、LLM 可选改写解释（无证据因果词护栏，未配置回退确定性解释）。
  - 结算对账：订单 `gross_cents` vs 应收 `due_amount`（差异 = 预期 − 实际，正 = 应收少记 / 负 = 应收多记）；差异表（原单号/原记录 ID/凭证 ID/证据状态/收款核验/待验证假设/下一步取证）、未匹配两方向（有预期无结算 / 有结算无预期）、一单多条、币种不一致、待补证据、退款单分流核对（退货单 `refund_view`）、缺 `economics` 待补明细、**商业发票逐单匹配**（按 `/commercial-invoices?source_resource=sales-orders&source_id=订单ID`；仅 confirmed 有效，draft/void 不计有效，金额/币种/未登记/查询失败分型；发票一致不代表已收款）、对平明细（金额对平 ≠ 已收款）、AP 参考查询（不参与销售结算差异）。
  - 月末回刷与历史：运行记录表（run_id / 口径版本 / 数据源 / SKU / 业务期间 / 观察时间 / 摘要）；同参数重跑自动显示与上一版的指标变化；可任选两次同类型运行对比（不修改历史）。记录落盘 `data/state/finance_runs/`，永不覆盖旧结论；支持单次利润桥/对账结果 JSON 导出。
- 按范围决策，广告经营 Agent 与智能售后客服 Agent 不再提供页面（通用规则模块 `rules/ads.py`、`rules/after_sales.py`、`rules/knowledge.py` 保留并用于金样自检）；选品页签支持 Markdown 报告与结构化 JSON 下载；智能供应链页签支持本次运行 JSON 下载（检查点/PO/审批/证据）。

## 选品分析 CLI（FR-017）

```bash
python -m src.interface.cli                       # 交互模式（/help /tools /clear /cache [/cache clear] /history /exit）
python -m src.interface.cli "趋势分析 pet water fountain 英国站 过去3个月"   # 单次执行并输出 Markdown
```

- 输入自然语言后经同一 `ProductResearchRouter` 路由：完整调研输出 Markdown 报告；单工具输出状态/置信度/证据/关键结果/结构化 JSON；问答输出回答与来源；单工具失败或无对应工具按 FR-002 降级问答并保留失败诊断。
- `/cache` 展示选品缓存 TTL/条数/命中/未命中，`/cache clear` 清空缓存；`/clear` 清空会话历史；`/exit` 退出。
- 未配置 LLM 时问答使用内置知识库（流程/注意事项/利润/趋势/关键词/评论/供应商/评分/类目/竞品/站点/数据来源/能力指引），明确标注来源，不编造实时数据。

## 测试与冒烟

```bash
python -m pytest                      # 离线测试（含 Streamlit AppTest 与九步 Pipeline）
python scripts/smoke_erp.py --json-out output/phase1_smoke_erp_report.json
python scripts/pull_erp_snapshot.py --sku TEE-RD-S --as-of 2026-03-31   # 拉取补货数据到 data/erp_snapshots
python scripts/pull_erp_snapshot.py --list                              # 查看已有本地快照
python scripts/build_erp_samples.py --list                              # 查看内置样本及各自补充项
python scripts/build_erp_samples.py                                     # 重建全部本地样本（含补充项）
```

最新实测结果：

- `pytest`：433 passed（Phase 1 契约/客户端/仓储 + Phase 2 规则/控制面/金样 + Phase 3 自动补货/选品分析/销量预测/库存优化/审计与策略版本/持久化 + 供应链闭环（PO/写回校验/FAILED/到货确认/审批角色/活动日历/策略版本持久化）+ 选品意图路由/通用问答/LLM 适配器/CLI + 财务对账（口径/利润桥/报表穿透/敏感性/结算对账/退款单/回刷/护栏/页面）+ Phase 4 工作台（运行索引/首页/审批中心/全局审计/导出）+ 选品重建（11 个模拟问题参数路由/公开评论抓取与回退/关键词兜底/评分理由/报告章节/stream_run/页面交互）+ 只读补齐（逐单发票匹配/ERP customer-voice/ERP supplier-quotes/ERP 促销活动日历）+ 本地 ERP 快照（拉取/离线快照源/显式补充项与样本/停止横幅单次展示/供应商状态与报价有效期口径）+ 供应链页精简（页面数据源仅真实 ERP 与本地快照；运行角色/自治档收进高级选项并说明用途）+ 幂等冲突停止提示（换新幂等键重跑指引）+ 状态条数上限归档/轻量可观测性/边界测试/页面精简/规格§18同步 + 选品评分覆盖不足封顶 C（避免 1/5 维度仍显示 A 级）+ 全局界面主题美化（`interface/theme.py` + `.streamlit/config.toml`））
- 金样自检：**20/20 PASS**（ACC-011/012/013/017/026/027/028/029/030/031/032/033/034/037/038/040/041/042/043/045）
- GitHub Actions：`.github/workflows/ci.yml` 离线执行 `pytest` 与金样自检（不需要 ERP 凭据）
- 财务对账真实只读实测（2026-12-25，`TEE-RD-XL @ 2025-12-01~07`）：`/sales-report?kind=profit` 四项（净结算 1055.47 / 平台费用 169.03 / 售出成本 274.12 / 贡献利润 781.35）与订单 `economics` 复算逐项一致（差额 0.00）；结算对账 32 单金额对平（0 差异）、1 单退款单核对一致、1 单已取消不计入；缺 `economics` 的 2026 演示订单走待补明细/缺经济快照路径不按 0
- 本地 ERP 快照（2026-12-26）：`python scripts/pull_erp_snapshot.py --sku TEE-RD-S --as-of 2026-03-31` 从 ERP 只读拉取 products 1 / replenishment 3 / inventory 6 / sales_orders（窗口内扫描 16145 单，保留含该 SKU 的 96 单）/ supplier_quotes 4 / suppliers 26 / sales_policies 2 / inventory_aging 6，落盘 `data/erp_snapshots/TEE-RD-S_2026-03-31.json`（约 195KB）；「本地 ERP 快照（离线）」数据源一键跑通：补货建议 24 件、货值 ¥936.00、`PENDING_APPROVAL` → 批准 → resume `EXECUTED_LOCAL` + PO 本地打桩，计划/预测/库存页签同样可用；真实 ERP 即时读取同一 SKU/日期同样跑通。
- 本地补货样本补齐（2026-12-26，`scripts/build_erp_samples.py`）：以 ERP 真实只读数据为底，对缺失 SKU 显式补充并在快照 `meta.supplements` 逐项留痕（页面标「含本地补充（非 ERP 实测）」并可展开查看，行内 `supplement=true`）：`TEE-RD-S@2026-03-31`（纯 ERP，无补充，建议 24 件 / ¥936.00）；`RA10-20261113-01-TEE-BK-XL@2026-11-29`（补 1 条 FBA 仓库存，建议 5 件 / ¥125.00）；`HL-DEMO-BOX-GY@2026-11-29`（补补货规则 safety 7 天 + FBA 仓库存 + 供应商状态启用，建议 8 件 / ¥32.00）；`MY-DEMO-R002-BK-M@2026-11-29`（补箱规 10、安全库存 5 天、FBA 仓库存、2 条销量订单共 30 件，建议 10 件 / ¥100.00）。四份样本离线均可跑通到 `PENDING_APPROVAL`。
- 只读补齐真实实测（2026-12-26）：
  - 财务逐单发票：`TEE-RD-XL @ 2025-12-01~07` 33 单逐单向 `/commercial-invoices?source_resource=sales-orders&source_id=` 查询，0 单有发票记录（33 单 `missing`，不据此认定违规）；另抽 2026-09 订单验证正例 `SO-20260901-000364` confirmed `CI-S-20260901-1122343` 36.99 USD 与 `gross_cents=3699` 一致（`matched`），`SO-20260916-000001` 仅 draft 标 `draft_only`；
  - 选品 ERP 数据：`针织半身裙` 匹配 31 个 SKU，`customer-voice` 扫描 100 条即匹配 5 条真实评论（`SKT-OL-XS` 等；截断标记按请求条数判断），无商品匹配的关键词（如 `pet water fountain`）不发起评论扫描并回退原口径；`supplier-quotes` 10 个 SKU 返回 31 条报价（区间/交期/有效期/版本齐全），该批报价状态均为 `expired`，页面与报告按状态统计标注「有效 0 条」；
  - 活动日历：`DRS-BK-M` 从 `/sales-policies?kind=promotion` 读到 2 个启用促销窗口（PR-1/PR-2，2026-09-01~09-30，v61）；无匹配促销的 SKU（如 `TEE-RD-XL`）返回 `empty` 并标注未剔除
- 演示 SKU 勾稽：`daily_avg=4`、`target_qty=136`、`target_arrival_date=2026-04-20`、`net_gap=51`、`suggested_qty=72`、`cargo_value=2808.00`、`approval_route=auto`；库存事实 `on_hand=15 / fba=70 / reserved=90 / unavailable=114`（与 `docs/02_replenishment_decision_parameters.md` §三一致）
- 冒烟：**28/28 PASSED**（认证 1 + 只读 GET 27；含 `ad-report` 裸调用 200 与 `sales-policies` 冒烟默认 `kind=promotion`）
- 仅调用 `POST /api/auth-server/oauth/access-token` 与只读 GET；未调用任何写接口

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

1. 严格参数白名单：未知参数本地直接拒绝，不发请求；`limit` 1–200（`supplier-quotes`、`inventory-aging`、`accounts-receivable`、`accounts-payable`、`customer-voice`、`sales-policies` 实测上限 100）、`offset >= 0`。
2. `ad-report` 无必填参数，不接受 `limit`；`metrics` 是展示型字符串，计算取 `ad-traffic._cents`；`sales-report` 的 metrics 同样仅作口径对照。
3. 汇率证据 `evidence_status=missing` / `rate=null` → 缺汇率即停；不得用 `/exchange-rates` 回填历史订单。
4. 金额统一 Decimal；零分母返回 `None`（null），不返回 0% 或无穷大；财务成本折算高精度累加后按分舍入（避免逐单先舍入与 ERP 报表出现 0.04 级偏差）。
5. `inventory-aging` 的「待核对」/ `age_days=null` 标未知，不按 0 天计入滞销结论。
6. 广告汇总先加金额再相除，禁止行均值；实测仅 7 天归因。
7. 写侧：**默认关闭、按需授权**（部署级 `ERP_WRITE_SIDE_ENABLED` + 侧栏会话级开关，两者口径统一收敛到 `src/interface/write_side.py`）。已按 `docs/ERP-OpenAPI.yaml` v5.1.0 实现采购单真实写回（`POST /api/v1/purchase-orders` 与作废工作流 `POST /api/v1/workflows/purchase-orders/{id}/void`），由 `ERP_WRITE_SIDE_ENABLED=true` + ERP 凭据就绪时装配 `ErpPurchaseOrderWriter`：写前按 `custom_order_sn`/`order_sn` 查询既有单据保证幂等（命中则复用不重复创建）、POST 不自动重试、4xx 不可重试直接短路 FAILED、5xx/传输错误可重试；真实写入后回执 `erp_written=True`、`mode=erp`、运行状态 `EXECUTED` 并记录 ERP 单据号；关闭开关时仍使用本地打桩（`erp_written=False`、`mode=local_stub`），不伪装真实 ERP 写入。草稿/检查点/账本/策略版本/财务运行记录落盘 `data/state`，财务运行记录每条独立文件、永不覆盖。
8. 财务对账：预期 = 订单 `economics.gross_cents`、实际 = 应收 `due_amount`（毛额对毛额），差异 = 预期 − 实际；退款单从主对账分流；缺 `economics` / 成本为 0 且毛额 > 0 不按 0；金额对平 ≠ 已收款；商业发票逐单匹配仅作辅助佐证（`confirmed` 有效，`draft/void` 不计有效；发票一致 ≠ 已收款或平台已结算；未查到发票不据此认定违规；查询失败标待补证据），本模块不是银行到账核对，不写 ERP、不发起争议、不改账务。
9. 只读补齐来源（`docs/ERP-OpenAPI.yaml` v5.1.0）：`customer-voice` 默认 `visibility=active`（不含 deleted）、无 keyword/sku 服务端筛选，按匹配 SKU 客户端过滤且有页数上限；`supplier-quotes` 保留原币种不换算、过期/停用报价保留列示并标状态；`sales-policies` 的 `kind` 必填（冒烟默认 `promotion`），仅取 `enabled` 且命中 SKU 的有效期窗口；`commercial-invoices` 按订单查询时 `source_resource` 固定取 `sales-orders`（不是 `purchase-orders`）。`/logistics-costs` 实测 HTTP 500，未接入。

## Phase 1 验收对照

| 计划书任务 | 状态 |
|---|---|
| 初始化 Streamlit 工程（UI 层、纯 Python 业务层、配置、环境变量、脱敏日志） | 完成 |
| ERP 客户端：token 刷新、Bearer、分页（上限 200）、白名单、条件下推、TLS、错误封套、重试 | 完成 |
| 领域端口与金样仓储（Sales/Inventory/InTransit/Rule/Draft/Supplier/ERP/LLM 占位） | 完成 |
| 一致性快照与缓存（ERP 查询 TTL + 选品 6h TTL） | 完成 |
| 28 接口空参数/最小参数只读冒烟 | 28/28 通过 |

## Phase 3 第一批：智能供应链 Agent（自动补货，FR-019 ~ FR-041）

| 环节 | 实现 | 关键口径 |
|---|---|---|
| 输入构造 | `agents/replenishment_inputs.py` | 页面数据源：真实 ERP（条件下推 `/sales-orders`，`/shipments` 无 SKU 粒度数量时保守不抵扣）、本地 ERP 快照（`adapters/erp_snapshot.py`，离线复放快照记录）；演示金样（§三 `TEE-RD-S @ 2026-03-31`）与离线金样 JSON 输入构造保留给规则测试/自检，不再作为页面数据源 |
| 决策与库存事实 | `agents/replenishment.py` + `rules/replenishment.py` | 决策计算链 9 字段 + 库存事实 4 字段；`status` 输出 `ok`/`stop`；`approval_route` 按金额档位；净缺口只扣可售 `on_hand + fba + 有效在途` |
| 停止短路 | 同上 | 8 类停止码命中即 `STOPPED`、落检查点与账本，不建草稿、不擅自减量 |
| 供应商 | `rules/suppliers.py` | 合规硬过滤 + 40/30/20/10 加权；无合规供应商即 `no_compliant_supplier` |
| 采购草稿与幂等 | `MemoryDraftRepository` | 同幂等键同内容返回同一回执，重复运行复用既有草稿与审批单；同键换数量 → `idempotency_conflict` |
| 审批与检查点 | `ApprovalMachine` + `CheckpointStore` | `PENDING_APPROVAL` → `APPROVED` → `resume`（仅 `LOCAL-DRAFT-ONLY` 本地回执，未写 ERP）；多级审批需全体成员批准；`buyer` 不可 resume |
| 解释与账本 | `explain_run` + `ActionLedger` | 确定性拼装只解释不演算；每条账本盖章 `policy_version`、审批引用、幂等键 |

## Phase 3 第二批：选品分析 Agent（FR-003 ~ FR-016）

| 环节 | 实现 | 关键口径 |
|---|---|---|
| 适配器归位 | `adapters/amazon_crawler.py`、`amazon_product.py`、`amazon_autocomplete.py`、`google_trends.py`、`supplier_1688.py` | 原 `docs/爬虫/` 文件保留不动；独立演示页位于 `src/interface/*_demo.py` |
| 九步 Pipeline | `agents/product_research.py` | 固定顺序：市场概览→趋势→类目→竞品→评论→关键词→利润→供应商→综合评分；商品详情抽样抓取一次并复用至市场品牌、竞品、评论、类目；竞品 ASIN 传给评论分析 |
| 两项终止 | `rules/product_research.py` | 趋势 `down` 立即终止后续 7 步；利润率低于目标（默认 25%）终止供应商与综合评分 |
| 市场概览 | `analyze_market` | 搜索页解析结果总数（约数）+ 价格/评分/评论统计；品牌来自抽样商品详情页并标注样本量；无品牌字段仍标未知 |
| 类目穿透 | `build_category_tree` | 仅使用商品详情页面包屑构造根→末级类目链（节点 ID/层级/BSR 观察值）；类目规模以搜索结果总数作代理并标注；已删除文档未要求的 Best Sellers 榜单抓取与 Top 商品输出（减少一次外网请求与硬编码 `pet-supplies` 兜底） |
| 竞品分析 | `analyze_competitors` | 抽样商品详情：BSR、预估月销（15000/√BSR，启发式）、品牌/卖家、页面完整度（标题/五点/图片/视频/A+/价格，满分 100）；未抽样行页面完整度留空不评分（避免与详情 100 分口径混用） |
| 评论分析 | `analyze_reviews` + `amazon_product.py` + `amazon_reviews.py` | 优先尝试抓取公开逐条评论（星级/标题/正文/日期/已验证购买/有用票数；公开评论页被登录/风控拦截或验证码则不绕过并记录原因）；实际评论可用时情感按逐条评论星级、卖点/痛点/改进建议按评论文本词典匹配；未取得时回退抽样详情页星级分布（按评论数加权）+ Amazon「Customers say」摘要并显式标注「非逐条评论」与拦截原因 |
| 关键词研究 | `analyze_keywords` + `amazon_autocomplete.py` | Amazon 联想词；竞争度按词数（>=5 低 / >=3 中 / 其余高）；搜索量与 CPC 为估算并逐项标注；联想词不可用时按 **FR-009 预设扩展词兜底**（`preset_keyword_suggestions`，来源/说明标注「非实时搜索建议」，置信度 Low，原诊断保留） |
| 供应商寻源 | `analyze_suppliers` + `supplier_1688.py` | 1688 频道页报价/起订量/供应商/链接，排除滤芯等配件（保留含滤芯整机），按价格升序；支持报价/起订量过滤（意图路由自动解析「采购单价不超过 X 元人民币」「起订量不超过 N 件」）；店铺评分/营收/联系方式页面不返回则标 null；**Alibaba 国际站本期未接入并在数据/报告/页面明确标注** |
| 参考参数回填 | `agents/product_research.py::suggest_reference_params` | 按关键词实时取 Amazon 搜索价格中位数作参考售价、1688 报价中位数 ÷ 7.1 作参考成本（不含头程/关税）；失败或无样本返回 None + 原因，不编造；成本低于售价 3% 时警示可能匹配到配件；1688 过滤通用配件（手机壳/膜/数据线等），搜配件本身时不排除 |
| 价格解析修复 | `amazon_crawler.py` / `parse_price` | 优先取 `.a-offscreen` 完整价，修复 `.a-price-whole` 自带尾点导致 `$76..49` 被截断为 76 的精度问题；搜索页无卡片时重试一次并记录空壳页诊断 |
| 利润规则表 | `compute_profit` | 默认售价 $29.99、成本 $8.50、佣金 15%（最低 $0.30）、FBA 按尺寸档位查表、仓储/头程/关税可配置；逐项标注规则表来源 |
| 五维评分 | `score_product` / `build_score_stage` + `derive_dimension_scores` | 30/15/25/20/10；供应链维度按 1688 报价可得性/候选数/起订量/与计划成本对比；缺失维度排除分母并标注覆盖度，不按 0 分计；输出 `action_label`（建议进入/谨慎评估/建议放弃）、各维度得分理由 `dimension_reasons` 与 `decision_summary` |
| 缓存与报告 | `TTLCache` + `build_research_report` | 按「工具名+参数」缓存 6 小时并标记 `cached`（含公开评论；失败不缓存）；Markdown 报告含执行摘要、市场概览、趋势分析、类目穿透、竞品分析、评论洞察、关键词策略、利润测算、供应商信息、综合评分与建议（含评分理由表）、结论与证据表（来源/证据/置信度/更新时间）、**关键假设（利润测算）**、待补数据清单与**下一步行动建议** |

### Phase 3 第四批：选品交互层补齐（FR-001 / FR-002 / FR-014 / FR-017 / FR-018）

| 环节 | 实现 | 关键口径 |
|---|---|---|
| 意图识别 | `rules/intent.py` | 11 类意图：full_pipeline / market_overview / trend / competitor / profit / keyword / review / supplier / category / score / qna；显式工具词/问句引导词/「怎么做」问句优先规则判定；无法识别默认 qna；未抽取到关键词时用原始输入；站点 US/UK/DE/JP/CA（默认取配置 `DEFAULT_SITE`）；抽取 timeframe/售价/成本/目标利润率/采集条数；仅当规则低置信默认 qna 且 LLM 可用时尝试 LLM 分类（要求 JSON），解析失败回退规则并注明原因（ACC-022） |
| 意图路由 | `agents/product_research_router.py` | full_pipeline → 九步 Pipeline；具体工具 → `agent.run_tool(intent, request)` 单阶段执行并共用 6h 缓存键；单工具返回 None/降级/异常 → 按 FR-002 降级通用问答并保留失败阶段诊断；qna → 通用问答 |
| 单工具与进度 | `agents/product_research.py` | `run_tool` 覆盖 9 个单工具（score 需上游五维：内部跑 Pipeline 后返回 score 阶段）；`run(on_event=...)` 推送各阶段 running/ok/degraded/skipped 事件（回调异常不影响调研）；报告生成异常降级为各模块 JSON 摘要（FR-013） |
| 通用问答 | 路由器 `_answer_question` | LLM 可用 → 调用 LLM（语言跟随用户、限定选品范围、禁止编造实时数据/费率/收益）；LLM 未配置或调用失败 → 内置知识库 13 类主题确定性回答并标注来源；未命中给能力指引（不编造）；工具失败上下文会写入回答/LLM 提示 |
| LLM 适配器 | `adapters/llm_client.py` | OpenAI 兼容（`/chat/completions`，Bearer；DeepSeek/硅基流动等）+ Anthropic（`/v1/messages`，x-api-key + anthropic-version）；provider 显式配置或按 base_url/model 推断；错误不回显 API Key；缺 Key 返回 `UnavailableLLM` |
| 配置管理 | `config.py` | 新增 `LLM_PROVIDER`、`ANTHROPIC_API_KEY`（repr=False）、`LLM_TIMEOUT_SECONDS`、`DEFAULT_CURRENCY`、`CRAWLER_TIMEOUT/MAX_RETRIES/DELAY`；`public_summary()` 脱敏展示 |
| CLI | `interface/cli.py` | `/help` `/tools` `/clear` `/cache` `/cache clear` `/history` `/exit`；自然语言经路由器输出 Markdown（报告/单工具 JSON/问答+来源）；支持单次执行参数；EOF/Ctrl-C 优雅退出 |
| Web 选品页 | `interface/streamlit_app.py` | 「九步选品调研」+「智能助手」双页签；运行中占位表实时更新各阶段状态；新增竞品价格条形图、评论星级与情感占比图、五维得分图（趋势曲线保留）；智能助手显示意图/关键词/站点/路由/判定依据/结果/会话记录，完整调研结果同步到九步页签 |

参考参数实测（2026-12-24）：`huawei phones` @ US 采集 Amazon 20 条价格中位数 `$1078.00`（区间 `$27.99~$2099.99`）；1688 曾返回手机壳类配件导致成本异常低，已加通用配件过滤与「成本<售价3%」告警。Amazon 与 1688 均出现间歇性限流空壳页，此时页面如实提示未获取项并保留原输入，不覆盖、不编造。

按业务说明对齐记录（2026-12-24 晚）：① 删除 Best Sellers 榜单抓取、`amazon_category.py`、`top_products`/`best_sellers_root_slug` 与页面榜单展示（文档类目穿透只需类目树/层级/BSR/规模描述）；② 删除关键词预设扩展词兜底，Autocomplete 失败改为显式降级空结构；③ 删除未使用的 `weight_kg` 假设与卡片残缺版页面完整度打分；④ 利润测算报告新增「关键假设」；⑤ 评论词典泛化到 3C/通用消费品；⑥ 主表单精简，高级采集/过滤参数收进折叠区。

定稿说明（2026-12-26 选品页面与功能重建，按 `docs/00_跨境电商 Agent 平台需求规格说明书.md` §8.1 与 `docs/01_选品调研九步流程业务说明.md` 对齐）：① 保留双页签结构但重排为场景驱动，页面从 `streamlit_app.py` 拆出为 `interface/product_research_page.py`；② 修复自然语言问句关键词提取与附加参数：11 个模拟问题全部识别正确、关键词均抽为「宠物饮水机」（Q11 为 ASIN SKU），支持「采购成本 40 元人民币」按汇率折算 USD、「采购单价 ≤50 元人民币 / 起订量 ≤100 件」进入 1688 过滤、「排名前十」limit=10；③ 新增 `adapters/amazon_reviews.py` 尝试抓取公开逐条评论（被登录/风控拦截不绕过，显式回退摘要口径）；④ 关键词联想词不可用时按 FR-009 预设扩展词兜底并标 Low（覆盖此前 2026-12-24 的显式降级做法）；⑤ 综合评分新增各维度得分理由，报告补齐规格要求的全部章节与下一步行动建议；⑥ 新增通用问答「ASIN 与 SKU 区别」知识条目；⑦ 新增 `stream_run()` 阶段事件流。

只读数据补齐记录（2026-12-26，依据 `docs/ERP-OpenAPI.yaml` v5.1.0，仅只读 GET）：① 契约新增 #27 `customer-voice`、#28 `sales-policies`，`commercial-invoices` 增加 `invoice_no / source_resource / source_id`；② 财务对账新增 `rules/invoice_matching.py` 逐单发票匹配（仅 confirmed 有效；draft/void/missing/查询失败分型；仅作发票佐证，不替代应收与收款核对），真实 2025-12 订单无发票记录按 `missing` 列示、2026-09 订单验证 matched/draft_only 正例；③ 选品新增 `adapters/erp_selection_data.py`：评论优先取 `customer-voice`（按 `/products?q=` 匹配 SKU 后客户端过滤，扫描有页数上限，无匹配回退公开评论/摘要），供应商阶段补充 `supplier-quotes`（原币种、交期、有效期、版本、状态统计）；④ 活动日历合并 ERP 促销窗口（`load_erp_promotion_calendar` / `combine_activity_calendars`），证据分别记录 local/erp 状态；⑤ 写侧已实现但默认关闭（`ERP_WRITE_SIDE_ENABLED=false` 时仍为本地打桩；开启后真实写入 `POST /api/v1/purchase-orders`，联调见 `scripts/erp_write_smoke.py`）；`/logistics-costs` 实测 HTTP 500 未接入。

真实外网冒烟（2026-12-24，最终代码实跑）：`pet water fountain` @ US，9 步全部 `ok`（整步降级 0，耗时约 81s）：搜索结果总数约 8,000、详情抽样 3 个 ASIN；类目路径 `Pet Supplies › Cats › Feeding & Watering Supplies › Fountains`，BSR 观察值 `#92 in Pet Supplies`；竞品详情覆盖 3/10、Listing 完整度均值 90.00；评论星级分布（评论数加权）`5星 71.64%`、正面代理 `80.36%`，好评点 7 / 痛点 2；关键词 12 个（核心 1 / 长尾 11 / 低竞争 4）；1688 候选 10 家、报价 ¥7~¥999、中位价 ¥47.00；综合评分 `69.25 / B / go`，五维全覆盖。缓存命中后二次运行 0.0s。

## 已知限制与下一步

- 自动补货在真实 ERP 下以 `/sales-orders` 30 天窗口下推聚合销量；`/shipments` 无 SKU 过滤与 SKU 粒度数量，默认保守不抵扣（可在 `build_erp_inputs(include_shipments=True)` 显式开启扫描）。报价有效期按 as_of 与 `valid_from/valid_to` 判定（ERP 拉取日的 `status=expired` 在历史观察日窗口覆盖时视为有效），供应商主数据 `启用/合作中/正常` 视为在用；默认样本 `TEE-RD-S @ 2026-03-31` 在真实 ERP 与本地快照下均可跑通到 `PENDING_APPROVAL`。其他无完整 ERP 数据的 SKU/日期仍会按停止码诚实停止。
- 选品分析：评论分析优先尝试抓取公开逐条评论，公开评论页在真实网络环境常被重定向到登录/风控守卫页或验证码，平台不绕过并显式回退为抽样商品详情页星级分布（评论数加权）+ Amazon「Customers say」摘要口径（标注「非逐条评论」与拦截原因）；搜索量/建议 CPC/预估月销为启发式估算；类目规模为搜索结果总数代理；1688 频道页不返回店铺评分/营收/联系方式（null）；1688 主搜索页有风控，改用公开频道页，关键词需 GBK 可编码；关键词依赖 Amazon Autocomplete，不可用时按 FR-009 预设扩展词兜底并标 Low（非实时搜索建议）；FBA 费用为内置可配置规则表而非实时平台费率。
- 选品交互层已补齐 FR-001/002/014/017：11 类意图规则识别 + LLM 辅助（仅歧义问句）、单工具共用 6h 缓存、通用问答（LLM 可用时调用，否则内置知识库降级并标注来源）、CLI（/help /tools /clear /cache /history /exit）、Web 智能助手与图表/实时阶段进度；`stream_run()` 已实现阶段事件级流式（逐阶段事件刷新步骤条），未实现逐 token 输出。
- 供应商寻源仅接入 1688 频道页；FR-011 提到的 Alibaba 平台未接入（未绕过其反爬/登录）；1688 数据只读公开频道页，字段缺失标 null。
- LLM 适配器（OpenAI 兼容 + Anthropic）已实现；本轮以本地 `.env` 的 OpenAI 兼容端点真实调用验证了通用问答路径（回答来源标注 LLM），Anthropic 与意图分类 LLM 路径仅经离线夹具验证；真实 LLM 可用时个别问句分类以 LLM 结果为准，解析失败会回退规则。
- 低样本默认阈值 50 件为可配置保护值（规格未给固定数值）；引用核验基于确定性表述规则（可申请/已批准/已退款/保证到账），不替代语义模型。
- LLM 未配置或调用失败时问答显式降级为内置知识库并标注来源；LLM 不参与任何确定性数值计算（补货/利润/评分等仍由规则引擎计算）。
- 金样仓储仅含少量示例数据；账本/草稿/检查点/策略版本注册表/跨 Agent 运行索引持久化到 `data/state`（JSON/JSONL，`APP_STATE_DIR` 可覆盖，重启后审批、续跑、策略版本激活态与工作台运行历史可恢复）；选品缓存仍为进程内状态。
- Phase 4 工作台已实现：工作台首页、统一审批中心、全局审计与导出中心；运行索引只保存摘要（不改写各 Agent 原始记录）；审批中心复用既有 RBAC 与审批状态机，未放松任何权限边界。多会话共享同一本地 `data/state` 目录，未做账号体系（规格 V1 明确不含）。
- 采购单 PO 与写回（FR-027/028/029/034/035/037）已实现：PO 状态 pending_approval/confirmed/rejected/failed、审批引用、同幂等键只分配一次 PO 号、失败短路 FAILED、resume 写回并调用审批单 EXECUTED、到货跟踪按检查日期与只读 `/purchase-orders` 实绩确认。**真实 ERP 写入已实现（默认关闭）**：按 `docs/ERP-OpenAPI.yaml` v5.1.0 接入 `POST /api/v1/purchase-orders` 与作废工作流，`ERPClient.post_json()` 提供写方法（写契约字段白名单本地校验、POST 不自动重试、401 刷新 token 重试一次）；`ErpPurchaseOrderWriter` 负责写前幂等查询与回执（`erp_written=True`、ERP 单据号），`ERP_WRITE_SIDE_ENABLED=true` 且凭据就绪时装配；关闭时继续使用本地打桩（`erp_written=False`）。联调脚本 `scripts/erp_write_smoke.py` 已实测：创建 → 回读校验 → 幂等复用 → 作废清理全部通过。
- 活动峰值剔除（FR-019）数据源为本地活动日历 `data/activities/promotions.json` + ERP `/sales-policies?kind=promotion` 促销窗口（按 `eligible_skus` 与 `valid_from/valid_to`，仅 enabled；与本地窗口去重合并，证据分别记录 local/erp 状态）；两者均无窗口 → 未剔除并显式标注；不从销量反推活动窗口；疑似促销峰值若未被活动日历覆盖，仅在证据中计数提示、不自动剔除。
- 只读补齐边界：ERP `customer-voice` 无 keyword/sku 筛选参数，选品侧先按 `/products?q=` 匹配 SKU 再客户端过滤（扫描页数上限默认 20 页×100 条，仅查询前 5 个匹配 SKU 的报价，截断显式记录）；ERP 数据集为服装类合成数据（`/data-contract` 标 `kind=synthetic`），宠物等关键词匹配不到商品时不发评论扫描、直接回退公开评论/摘要口径；`supplier-quotes` 报价按状态注明（该批针织半身裙报价均为 `expired`）；`/logistics-costs` 实测 500 未接入；未调用任何 ERP 写接口。
- `/inventory-aging` 实测服务端 `limit` 上限 100（`limit=200` 返回 400 分页参数越界），库存优化按 `offset` 翻页（最多 20 页）并记录截断；真实 `/inventory` 行不含 `defective/unavailable_other`，不可用库存标「未知」并提示读 `/stock/balances`，不按 0 处理。
- 库存优化/销量预测的建议与疑似异常（断货/促销峰值）均为确定性提示，需人工核实，不构成事实结论。
- 财务对账 Agent 已实现 FR-042 ~ FR-056 的确定性规则/对账/解释/护栏/回刷，但：只读分析，不写 ERP、不发起费用争议、不改账务、不改退款；对账只核对订单 `gross_cents` 与应收 `due_amount`（非银行到账核对，金额对平 ≠ 已收款）；应收接口无期间字段（周期按订单归属月归属，无法独立验证跨期）；应收/应付列表不做全量扫描（`limit` 上限 100，逐单查询；「有结算无预期」在真实模式下依赖额外单号，演示金样覆盖）；`economics` 为订单级快照（含其他 SKU 的订单按整单计入并在证据标注，未按 SKU 拆分）；商业发票已支持按订单 ID 逐单匹配（`source_resource=sales-orders + source_id`；仅 confirmed 有效，draft/void 不计有效，缺发票不认定违规；历史 2025-12 订单无发票记录，2026-09 订单有正例）；广告费未按店铺级扣减（单 SKU 标未分摊），头程与管理费未知；退款单成本回转需检验/库存处置证据，不自动冲回。
- 范围决策：广告经营 Agent、智能售后客服 Agent 不再实现页面与编排（规则层通用模块保留用于金样自检）。
- Git 已初始化并推送至 `https://github.com/Li-zero123/cross-commerce.git`；GitHub Actions 离线 CI 已配置（`.github/workflows/ci.yml`：pytest + 金样自检）。
- 可选遗留（不阻塞验收）：选品 Alibaba 平台源（页面/报告已标注未接入；ERP customer-voice 仅覆盖 ERP 商品主数据匹配到的 SKU）、token 级流式输出、真实 ERP 写入（已实现且可授权开启，默认仍关闭 → 本地打桩）、银行到账核对（无数据源）；`/logistics-costs` 接口异常待服务端修复。
