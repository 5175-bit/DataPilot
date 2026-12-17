Version: 2026.1

## MET-001 | GMV 商品交易总额口径 | domain: transaction
平台标准 GMV（Gross Merchandise Volume）定义为有效履约订单（`order_status IN ('delivered', 'shipped')`）中 `order_items` 表的 `SUM(price + freight_value)`。已取消订单（`canceled`）严禁计入有效 GMV，需单独统计取消金额。

## MET-002 | 净商品销售额与运费收入拆分 | domain: transaction
净商品销售额（Net Merchandise Sales）仅统计有效订单的 `SUM(order_items.price)`，不含运费 `freight_value`。做品类定价分析时必须使用 `price`，做买家实付总负担分析时使用 `price + freight_value` 或 `order_payments.payment_value`。

## MET-003 | 客户满意度均分与差评率口径 | domain: experience
基于 `order_reviews.review_score`（1 至 5 星整数）：满意度均分为 `AVG(review_score)`；差评订单定义为 `review_score IN (1, 2)`，差评率 = 差评订单数 / 已评价订单总数。未产生评价的在途或取消订单不计入分母（关联时须注意 INNER JOIN 与 LEFT JOIN 的分母差异）。订单有多条评价时，只要有一条为 1 或 2 星，就将该订单标为差评，且在分母只计一次。

## MET-004 | 物流延迟签收率（Late Delivery Rate） | domain: logistics
仅针对已实际签收订单（`order_delivered_customer_date IS NOT NULL`）：当 `order_delivered_customer_date > order_estimated_delivery_date` 时判定为“延迟签收（is_late = 1）”，否则为“按时签收（is_late = 0）”。延迟签收率 = 延迟签收订单数 / 已签收订单总数。

## MET-005 | 运费负担率（Freight Ratio）与高运费标准 | domain: logistics
单笔商品明细的运费负担率定义为 `freight_value / NULLIF(price, 0)`。当 `freight_value / price > 0.25`（即运费超过商品本身价格的 25%）时标记为“高运费占比订单”，常用于排查偏远州买家弃单或取消率偏高的原因。

## MET-006 | 订单取消率（Cancellation Rate） | domain: transaction
订单取消率定义为 `SUM(CASE WHEN order_status = 'canceled' THEN 1 ELSE 0 END) * 1.0 / COUNT(*)`。做归因分析时建议对比高运费组与普通运费组、或不同州之间的取消率差异。

## MET-007 | 客单价（AOV）与组合支付口径 | domain: transaction
客单价（Average Order Value）= 有效订单总实付金额 / 有效去重订单数（`COUNT(DISTINCT order_id)`）。注意同一张订单在 `order_payments` 表中可能包含信用卡 + 优惠券（`voucher`）多行记录，汇总时须防止与多件商品明细笛卡尔积重复放大金额。对比支付方式差评率时，同一订单的同种支付方式只计一次。每种方式独立比较使用与未使用该方式的订单，同一比较的两组互斥。

## MET-008 | 假设检验与统计显著性判定规范 | domain: methodology
DataPilot 要求所有归因假设必须经过统计检验而非仅凭肉眼均值对比：两组连续指标对比采用不等方差安全的 **Welch 双样本 t 检验**，以双侧 `p < 0.05` 为统计显著、`p < 0.001` 为极显著；两连续变量关联采用 **Pearson 相关系数**，要求 `p < 0.05` 且 `|r| >= 0.15` 方可认定存在实质相关，未满足标准时记为证据不足（inconclusive）。显著且与预设方向相反时，才判定方向性假设不成立（refuted）。订单级差评率使用差评与非差评计数做双侧 Fisher 精确检验，对多种支付方式的 p 值使用 Holm 校正。

## MET-009 | 帕累托二八贡献拆解规范 | domain: methodology
当某项全局异常（如延迟差评或订单取消）被证实后，下一步下钻须按区域（`customer_state`）、卖家（`seller_id`）或品类（`category_translation`）计算各分组占全部异常总量的百分比（Share %）与累计占比（Cumulative %），用前 20% 分组（向上取整）的贡献是否达到 80% 检查二八标准，同时报告累计达到 80% 所需的分组数。不足 5 组时仅描述占比。

## MET-010 | 数据缺失边界与反伪因果红线 | domain: governance
当前数仓仅包含 Olist 9 张交易、履约、支付、商品与评价表，**不含广告投放费用（Ad Spend）、商品采购成本（COGS/毛利）、网站流量曝光转化率、客服聊天文本或天气数据**。遇到询问“广告投产比 ROI”“净利润下滑原因”等问题时，必须明确澄清数据缺失边界，严禁编造外部因果结论。

## MET-011 | SQL 静态语法树（AST）安全治理规范 | domain: governance
所有面向分析库的查询必须通过 SQLGlot AST 白名单审查：仅允许针对授权 9 张业务表的单条只读 `SELECT` 语句，硬性拦截 `DROP / DELETE / UPDATE / INSERT / ALTER / PRAGMA`、多语句堆叠以及访问系统内部 `users` 认证表；未声明或超限查询自动强制收紧 `LIMIT <= 200`。

## MET-012 | 客户隐私脱敏与敏感明细导出审批（HITL） | domain: governance
依据企业数据安全分级制度，`customer_unique_id` 与 `customer_zip_code_prefix` 属于受控客户标识字段，常规分析查询仅允许对其做 `COUNT / GROUP BY` 聚合，禁止直接 `SELECT` 明文拉取。若业务确需导出底层客户/订单敏感明细 CSV，必须调用导出申请工具触发 **Human-in-the-Loop（HITL）**，经数据安全主管（`manager`）人工批准后方可下载。
