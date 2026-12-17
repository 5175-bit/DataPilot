# DataPilot 评测说明

[返回 README](../README.md) · [SQL 与 Agent 题集](../data/evaluation/) · [检索题集](../data/evaluation/rag_unseen.json) · [指标字典](../data/knowledge/metrics_dictionary.md)

历史评测使用 `deepseek-chat`，每题独立运行一次。2026-12-17 复核时使用上传版代码重新执行已保存的 SQL，核对 Agent 事件和云端回答，重跑本地检索与 Olist 公开数据验证。下列云端结果来自原始运行，复核没有再次调用模型。仓库保留题集、评分代码和汇总结果，未包含原始会话与逐题模型响应。

## SQL 与 Agent

2026-12-16 在独立 SQLite 库上执行。固定种子生成 240 笔订单、240 行商品明细、266 条支付记录和 200 条评价。组合支付会使直接关联后的订单重复计数。每单仅有一条商品明细，因此这组数据对多商品订单的覆盖有限。

| 任务 | 原题重跑 | 新增题 | 合计 |
| --- | ---: | ---: | ---: |
| 生成 SQL 并成功执行 | 10/10 | 39/40 | 49/50 |
| 严格匹配参考结果 | 7/10 | 36/40 | 43/50 |
| Agent 端到端通过 | 2/4 | 19/20 | 21/24 |

### SQL 为什么能执行却没有通过？

模型根据问题、表结构和业务口径生成 SQLite 查询。通过 SQLGlot 校验后只读执行，最多返回 200 行。[评分脚本](../scripts/score_expanded.py)按行序和列序比较结果值，浮点数舍入至 4 位小数，忽略列名。本项目使用自建题集，分数不代表官方 BIRD 基准成绩。

| 未通过的题目 | 复核发现 |
| --- | --- |
| BIRD-03、BIRD-04、BIRD-06、EXT-33 | 数值一致，但行序、分组标签或返回类型不同。严格评分保留这 4 次失败 |
| EXT-08 | 取消状态拼成 `cancelled`，实际编码为 `canceled`，8 月取消单数从 10 变成 0 |
| EXT-38 | 按订单汇总后，按状态分组时漏用 `SUM`。取消订单的实付总额应为 13,407.69，返回 322.47 |
| EXT-27 | 子查询直接输出敏感标识，触发隐私规则，未执行 |

题目和参考 SQL 见[基础题](../data/evaluation/bird_sql_cases.json)、[补充题](../data/evaluation/sql_unseen_cases.json)和[新增 40 题](../data/evaluation/expanded_sql_cases.json)。

### Agent 如何判分？

从 `DataPilotGraph.run_stream` 输入问题，检查结束状态、工具返回和回答。24 题中 23 题调用了模型，HYP-03 由本地数据边界规则处理。导出题以提交申请为终点，审批决定和实际下载另由[自动化测试](../tests/test_agent_hitl_and_mcp.py)覆盖。

| 题组 | 通过 | 主要检查项 |
| --- | ---: | --- |
| 原有业务场景 | 2/4 | 结束状态、假设判断及预期引用 |
| Welch 两组比较 | 5/6 | 方向、两组样本量、均值、p 值和证据编号 |
| Pearson 相关检验 | 6/6 | 方向、样本量、相关系数、p 值和证据编号 |
| 业务数值核对 | 8/8 | 两个参考值均出现在成功查询结果和回答中 |

三个失败任务分别暴露了不同问题。HYP-01 将并行分发和其他工具请求混在同一轮，计划校验失败。HYP-04 追问用途与时间范围，未提交导出申请。W-04 首次查询过度聚合，补查后证据正确，但最终状态仍为 `partial_evidence`。

[新增任务及参考计算](../scripts/expanded_tasks.py)指定了统计方法和假设方向。自动评分核对结构化证据，无法全面判断自由文本是否准确，数值题也可能漏掉两个指标标签互换的情况。

## 指标检索与问答

2026-12-14 使用 12 篇指标定义。本地向量模型为 `BAAI/bge-small-zh-v1.5`。回归集 18 题，开发集 48 题，未见集 72 题。以下只统计未见集，包含 24 道数值题与 48 道判断题。

| [检索方案](../datapilot/rag/retriever.py) | 命中数 | Hit Rate@3 | MRR@3 |
| --- | ---: | ---: | ---: |
| 原始 BM25 | 62/72 | 86.11% | 0.7523 |
| 单路向量 | **64/72** | **88.89%** | **0.7639** |
| RRF 三路融合 | 63/72 | 87.50% | 0.7593 |
| 规则重排（默认） | 62/72 | 86.11% | 0.7546 |

目标文档进入前三名算一次命中。MRR@3 取首个正确文档排名的倒数再求平均，未命中记为 0。RRF 融合原始 BM25、扩展查询 BM25 和向量检索三路排名，规则重排从融合后的前六篇中选出前三篇。

本次单路向量表现最好。例如 H021 询问尚未签收的逾期订单能否计入延迟签收率。向量检索把 MET-004 排在第一位，默认重排的前三篇没有它，模型回答「依据不足」。这个案例说明只观察最终答题分数容易漏掉检索问题。

| 默认检索结果 | 题数 | 答案值正确 | 答案值与引用均正确 |
| --- | ---: | ---: | ---: |
| 命中目标文档 | 62 | 61 | 61 |
| 未命中目标文档 | 10 | 5 | 0 |
| 合计 | 72 | 66 | 61 |

[云端评分](../scripts/eval_rag_cloud.py)只使用默认重排的前三篇资料。引用编号必须既出现在返回资料中，又属于该题的参考文档。答案值正确率为 91.67%，同时满足引用要求的比例为 84.72%。

## Olist 公开数据验证

在独立数据库中导入 [Olist Brazilian E-Commerce](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce) 的 99,441 笔订单。品类 GMV、价格与签收评分、运费与取消率三个离线流程均正常结束。这里验证的是数据导入和分析流程能否完整运行，未对云端回答打分。

价格与评分检验的样本相关系数为 −0.006。签收评分检验中，延迟签收组均分为 2.40，按时签收组为 4.29。各检验分别按订单号排序，取前 5,000 笔符合条件的订单。结果只描述各自样本。GMV 和分州贡献按全部符合条件的订单聚合。

## 复现命令

在[本地环境](../README.md#本地运行)中执行。生成的报告位于 `data/evaluation/`，默认由 Git 忽略。

### 本地校验

```bash
python scripts/eval_expanded.py sql --check
python scripts/eval_expanded.py agent --check
python scripts/prepare_embedding.py
python scripts/eval_rag.py --split unseen --require-dense
```

`--check` 只计算参考值。首次运行 `prepare_embedding.py` 会下载并校验模型。使用已有模型时，可配置 `DATAPILOT_EMBEDDING_MODEL_PATH` 并跳过下载。

要验证公开数据，请自行从来源页取得原始 ZIP，遵循其许可条款。以下命令在 `data/raw/` 创建独立数据库，不改动工作台的数据。

```bash
python scripts/eval_olist.py --zip "path/to/olist-public.zip"
```

### 调用真实模型

先在 `.env` 中配置云端接口，确保本地向量模型可用。以下命令会产生 API 用量。每次新测请为两组扩展评测指定同一个新运行名，同名目录会复用已保存的题目。

```bash
python scripts/eval_expanded.py sql --run trial01
python scripts/eval_expanded.py agent --run trial01
python scripts/score_expanded.py --run trial01
python scripts/eval_rag_cloud.py --split unseen --require-dense
```

如只需运行较小的初始 SQL 和 Agent 题集，可使用 `python scripts/eval_bird.py --mode api --live-sql`。该脚本的题量与扩展评测不同。

### 复核自己的运行记录

已有完整的 `trial01` 记录时，可以在本地重新计算参考值、执行保存的 SQL 并根据已有 Agent 事件评分。模型版本、输出和运行环境变化都可能影响新一轮实测结果。

```bash
python scripts/eval_expanded.py sql --run trial01 --replay
python scripts/eval_expanded.py agent --run trial01 --replay
python scripts/score_expanded.py --run trial01
```
