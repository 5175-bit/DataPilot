# DataPilot

DataPilot 是基于 **LangGraph 和 FastAPI** 的电商数据分析 Agent。用自然语言提出问题，就能查看统计结论、对应的 SQL 和指标定义。

[运行示例](#运行示例) · [Agent 工作流](#agent-工作流) · [评测结果](#评测结果) · [本地运行](#本地运行) · [复现评测](docs/EVALUATION.md)

## 运行示例

> 商品均价越高，评分越低吗？延迟签收的订单评分也更低吗？

在内置的 240 笔合成订单中，有 200 笔带评价。这些订单的商品均价与评分的相关系数为 **0.015**，没有足够证据支持负相关。延迟签收组的平均评分为 **1.75**，按时签收组为 **4.30**。这种差异反映了关联，不能单凭它确定因果关系。

![DataPilot 分析台展示价格相关性、签收分组检验和各州延迟差评订单的贡献占比](docs/images/analysis.png)

截图来自本地离线工作台。离线模式按问题选择预设流程，实际执行查询和统计检验。接入支持工具调用的模型后，Agent 可以自主规划查询、并行分析和补查证据。

<details>
<summary><strong>查看 SQL 实验室截图</strong> · 核对 125 条按时签收评价与 75 条延迟签收评价</summary>

SQLGlot 检查表权限和敏感列，限制返回行数。实验室展示改写后的只读 SQL、SQLite 查询计划和分组结果。

![SQL 实验室按签收情况比较两组评价数量和平均评分](docs/images/sql.png)

</details>

<details>
<summary><strong>查看指标知识库截图</strong> · 还没收到货的订单算延迟签收吗？</summary>

不计入。[MET-004](data/knowledge/metrics_dictionary.md) 只统计已签收订单，再比较实际签收时间与预计送达时间。检索结果同时展示口径原文和各阶段得分。

![工作台检索延迟签收率，首条结果为 MET-004 物流延迟签收率](docs/images/metrics.png)

</details>

## Agent 工作流

![云端 Agent 工作流。模型按需调用串行工具、分发并行只读任务或等待导出审批，再根据返回的证据继续分析或生成报告](docs/images/agent-workflow.svg)

- **并行分析**。LangGraph 通过 `Send` 首次分发 2–4 个独立任务。遇到临时查询错误时，仅失败分支重试一次。复核后可按编号补查。每次分析最多 3 批、8 轮规划与复核、32 次工具尝试。
- **证据核对**。统计工具计算检验结果并返回 `evidence_id`。模型提交假设编号、证据编号和预期方向，后端据此生成假设卡片。FastAPI 通过 SSE 推送工具进度和报告。
- **审批与恢复**。敏感明细导出会暂停任务，主管处理后从原检查点继续。下载前重新查询并核对内容摘要。普通分析中断后，只要检查点有效，原提问人就能从「诊断历史」继续任务。

[完整流程图与状态说明](docs/ARCHITECTURE.md) · [LangGraph 主图](datapilot/agent/graph.py) · [分析工具](datapilot/agent/tools.py) · [检索实现](datapilot/rag/retriever.py)

## 评测结果

以下为项目自建题集的单轮实测，云端模型为 `deepseek-chat`。SQL 与 Agent 使用 240 笔合成订单，RAG 使用 12 条指标定义和 72 道未见题。各项分母独立，结果仅适用于这些题集。

| 任务 | 评分标准 | 通过数 | 比例 |
| --- | --- | ---: | ---: |
| Text-to-SQL | 模型生成的 SQL 通过校验并成功执行 | 49 / 50 | 98.00% |
| Text-to-SQL | 查询结果与参考答案严格匹配 | 43 / 50 | **86.00%** |
| Agent 端到端 | 满足该题规定的结束状态、证据与答案要求 | 21 / 24 | **87.50%** |
| 指标检索 | 默认重排后，目标文档进入前 3 名 | 62 / 72 | 86.11% |
| 指标问答 | 答案值正确 | 66 / 72 | 91.67% |
| 指标问答 | 答案值与引用的指标编号均正确 | 61 / 72 | **84.72%** |

**为什么答对了 66 题，检索却只命中 62 题？** 逐题对照发现，检索命中的 62 题中有 61 题答案和引用均正确。另有 5 题虽未检索到目标文档，模型仍给出了正确答案，因此只计入答案正确率。

**公开数据验证**也单独运行过。使用 [Olist 公开数据集](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce)的 99,441 笔订单，离线跑通了品类 GMV、价格与签收评分、运费与取消率三个流程。各统计检验按订单号排序取前 5,000 笔符合条件的订单。该验证不计入上表。

[查看评分规则、检索方案对比、失败案例和复现命令 →](docs/EVALUATION.md)

## 本地运行

使用 Python 3.11，在项目根目录创建虚拟环境。

```bash
python -m venv .venv
```

Windows PowerShell 运行 `.\.venv\Scripts\Activate.ps1`，macOS 或 Linux 运行 `source .venv/bin/activate`。激活后安装依赖并启动服务。

```bash
python -m pip install -r requirements.txt
python -m uvicorn datapilot.main:app --host 127.0.0.1 --port 8090
```

打开[工作台](http://127.0.0.1:8090/)或[接口文档](http://127.0.0.1:8090/docs)。首次启动会初始化 SQLite 和演示数据，无需 API 密钥。Windows 安装依赖后也可运行 `.\run.ps1`。使用 PostgreSQL 可运行 `docker compose up --build`。

| 演示账号 | 密码 | 可以试试 |
| --- | --- | --- |
| `analyst` | `DataPilot123!` | 输入开头的问题，查看假设卡片并展开「证据溯源」 |
| `manager` | `DataPilot123!` | 分析师提交「导出差评客户明细」后，切换到主管账号处理申请 |

演示凭据公开，仅用于本机体验。分析查询只读，应用会保存会话、审批、执行记录和检查点。续跑需保留业务库和检查点文件，当前按单进程运行。

### 可选配置

将 [`.env.example`](.env.example) 复制为 `.env`，修改后重启服务。已设置的环境变量优先。

| 功能 | 启用方式 |
| --- | --- |
| 云端分析 | 设置 `DATAPILOT_LLM_MODE=api`，填写 `DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_MODEL` 和 `DATAPILOT_LLM_API_KEY`，使用支持工具调用的 OpenAI 兼容接口 |
| 向量检索 | 运行 `python scripts/prepare_embedding.py` 下载并校验 BAAI/bge-small-zh-v1.5，或设置 `DATAPILOT_EMBEDDING_MODEL_PATH`。未配置模型时，混合检索和重排使用原始及扩展关键词的 BM25 结果 |
| MCP | 初始化演示数据后运行 `python -m datapilot.mcp_server`，通过标准输入输出调用表结构、指标检索和只读查询工具 |

云端模式会把问题、会话上下文和工具结果发送到配置的模型服务，可能产生费用。可以试问「并行分析价格、延迟签收和支付方式与差评的关系，再汇总证据」。

### 测试

```bash
python -m pytest -q
python scripts/eval_bird.py --mode mock
python scripts/eval_rag.py
```

离线 SQL 回归使用预填候选语句。真实模型评测、历史记录复算与公开数据导入见[评测说明](docs/EVALUATION.md)。
