# DataPilot

DataPilot 是一个面向电商订单的分析工作台。输入「商品均价越高，评分越低吗？延迟签收的订单评分也更低吗？」，可以查看每个假设的统计结果、查询语句和引用的指标定义。

工作台使用 FastAPI 提供接口，通过 SSE 推送分析进度。LangGraph 负责工具调用、并行查询、断点续跑和敏感明细导出审批。实现细节见[分析与审批工作流](docs/ARCHITECTURE.md)。

## 本地运行

使用 Python 3.11，在项目根目录执行以下命令。

```bash
python -m venv .venv
```

Windows PowerShell 下执行 `.\.venv\Scripts\Activate.ps1`，macOS 或 Linux 下执行 `source .venv/bin/activate`。激活环境后安装依赖并启动服务。

```bash
python -m pip install -r requirements.txt
python -m uvicorn datapilot.main:app --host 127.0.0.1 --port 8090
```

Windows 也可在安装依赖后执行 `.\run.ps1`。使用 Docker 和 PostgreSQL 时，在项目根目录运行 `docker compose up --build`。

打开[工作台](http://127.0.0.1:8090/)或[接口文档](http://127.0.0.1:8090/docs)。首次启动自动生成 240 笔合成订单，默认离线运行，无需 API 密钥。

| 演示账号 | 密码 | 可体验的操作 |
| --- | --- | --- |
| `analyst` | `DataPilot123!` | 提问、预览 SQL、检索指标、申请导出 |
| `manager` | `DataPilot123!` | 审批导出申请、查看执行记录 |

演示账号和 Compose 数据库密码是公开的，仅用于本机演示。分析查询只读。应用会在本地保存会话、审批、执行记录和检查点。请勿直接将演示服务暴露到公网。

## 试用

- **离线分析**。以分析师身份输入「高运费订单的取消率是否更高？」。离线模式按问题选择预设的品类 GMV、差评、取消率或导出流程，统计结果由本地数据计算。
- **导出审批**。输入「导出差评客户明细」，切换到主管账号处理申请。批准后可下载 CSV。下载前会重新查询并核对内容摘要。
- **断点续跑**。服务中断后，原提问人可以在「诊断历史」中继续有有效检查点的分析。请保留数据库和检查点文件，并使用单进程运行。

## 可选配置

把 [`.env.example`](.env.example) 复制为 `.env`，按需修改并重新启动。已设置的环境变量优先。

| 功能 | 配置方式 |
| --- | --- |
| 云端分析 | 将 `DATAPILOT_LLM_MODE` 设为 `api`，配置 `DATAPILOT_LLM_BASE_URL`、`DATAPILOT_LLM_MODEL` 和 `DATAPILOT_LLM_API_KEY`。使用支持工具调用的 OpenAI 兼容接口 |
| 向量检索 | 运行 `python scripts/prepare_embedding.py` 下载并校验 BAAI/bge-small-zh-v1.5，也可设置 `DATAPILOT_EMBEDDING_MODEL_PATH`。缺少模型时，混合检索和重排使用原始及扩展关键词的 BM25 结果 |
| MCP | 初始化演示数据后，运行 `python -m datapilot.mcp_server`，通过标准输入输出调用表结构、指标检索和只读查询工具 |

云端模式会把问题、会话上下文和工具结果发送到配置的模型服务，可能产生费用。可以试问「并行分析价格、延迟签收和支付方式与差评的关系，再汇总证据」。

## 测试与评测

```bash
python -m pytest -q
python scripts/eval_bird.py --mode mock
python scripts/eval_rag.py
python scripts/eval_expanded.py sql --check
python scripts/eval_expanded.py agent --check
```

离线 SQL 回归使用预填候选语句。扩展题集的 `--check` 只校验参考答案。RAG 评测包含 18 道回归题、48 道开发题和 72 道未见题，加 `--require-dense` 可要求本地向量模型可用。生成的报告留在 `data/evaluation/`，默认由 Git 忽略。

如需评测真实模型，配置云端接口后按需运行以下命令。

```bash
python scripts/eval_bird.py --mode api --live-sql
python scripts/eval_rag_cloud.py --split unseen
python scripts/eval_expanded.py sql
python scripts/eval_expanded.py agent
python scripts/score_expanded.py
```

如需用 [Olist 公开数据集](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce)做离线分析，自行获取原始 ZIP 后执行 `python scripts/eval_olist.py --zip 路径/olist-public.zip`。脚本在 `data/raw/` 建立独立数据库，工作台继续使用合成数据。公开数据的使用和再分发请遵循来源页的许可条款。
