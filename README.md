# 估值模型

面向 A 股、港股和美股上市公司的 Python 研究与估值工具。输入证券代码和公司名称，程序会读取财报、公告、行情及研报，逐项预测未来三个财年的经营表现，生成**带公式的 Excel 估值模型、研究底稿和验表报告**。

研究人员可以从工作簿里的目标价追溯到收入、利润或普通股权益，再查看每项预测采用的假设和来源。需要调整情景时，可以在 Excel 中修改参数，也可以更新建模输入后重新出表。

[建模流程](#建模流程) · [快速开始](#快速开始) · [查看结果](#查看结果) · [续跑与重建](#续跑与重建) · [批量建模](#批量建模) · [开发与测试](#开发与测试)

## 项目能力

| 研究问题 | 项目如何处理 |
| --- | --- |
| 公司靠哪些业务赚钱？ | 从历年披露中识别业务分部，回填历史收入，按年度核对分部合计与报表金额。 |
| 未来三年的增长来自哪里？ | 逐项检索公告和研究材料，记录预测方法、参数、依据与结果，再汇总至利润表。 |
| 应该采用什么估值方法？ | 根据企业类型选择估值路径。普通企业以 P/E 为主，可用 DCF 交叉验证。银行、保险和券商采用 P/B。 |
| 如何复核预测？ | 查看逐项研究简报、预测卡和来源材料，对照机构预期，并检查工作簿公式、跨表引用及财务勾稽关系。 |
| 中途失败后如何继续？ | 保存阶段状态与逐项结果。续跑时检查已完成的产物，复用仍然有效的研究和预测。 |

## 建模流程

两类企业共用十个阶段。路由 Agent 根据目标证券的行业路径与主营业务选择估值流程。

```mermaid
flowchart TD
    A["证券代码与公司名称"] --> B["精确匹配上市证券资料"]
    B --> C{"路由 Agent"}
    C -->|普通企业| D["拆分业务并核对历史分部收入"]
    D --> E["逐分部预测收入，估算成本与费用"]
    E --> F["P/E 估值与可选 DCF 交叉验证"]
    C -->|银行、保险、券商| G["整理全年经营科目及历史数据"]
    G --> H["预测利润与分红，滚动普通股权益"]
    H --> I["预测每股净资产并进行同业 P/B 估值"]
    F --> J["撰写研究底稿与封面摘要"]
    I --> J
    J --> K["编译 Excel，校验公式与勾稽关系"]
```

**普通企业**以业务分部为预测单元。例如，研究制造企业时，可以分别查看各业务的收入驱动因素，再判断毛利率和费用率如何影响每股收益。相对估值页列出核心同业、模型给定的 P/E 及理由，并提供悲观、中性和乐观三种情景。

**银行、保险和券商**按行业科目预测全年经营结果。例如，研究银行时，可以分别复核利息净收入、手续费收入和信用减值损失，再从归母利润、分红和期初普通股权益推导期末每股净资产（BVPS）。中期披露用于对照，权益从上一完整财年末起算。

路由 Agent 使用匹配到的上市证券资料选择流程，判断及依据写入 `run_state.json` 和 `route_evidence.json`。`--method pe` 和 `--method pb` 用于校验所选流程。升级前的运行目录需要重新发起估值。

展开查看十个阶段及对应产物

| 阶段 | 普通企业 | 金融企业 |
| --- | --- | --- |
| 1. `historical_financials` | 财报、行情与公司资料 | 年报、普通股口径、同业及机构数据 |
| 2. `segment_split` | 提出候选业务分部 | 列出行业经营科目 |
| 3. `historical_fill` | 回填分部收入并逐年对账 | 整理完整财年历史数据 |
| 4. `segment_research` | 按分部生成简报与预测卡 | 按科目评估事件、证据与预测假设 |
| 5. `operating_cost` | 预测成本、毛利率与费用率 | 汇总利润，滚动普通股权益 |
| 6. `peer_valuation` | 筛选同业，确定基础 P/E | 计算 BVPS、同业 P/B 和目标价 |
| 7. `dcf` | 按配置计算现金流折现与敏感性 | 记录 DCF 不适用 |
| 8. `research_dossier` | 研究底稿、估值快照与封面摘要 | 研究底稿、估值快照与封面摘要 |
| 9. `build` | 编译 P/E 工作簿，可附 DCF 页 | 编译 P/B 工作簿 |
| 10. `certify` | 校验公式、引用和财务勾稽 | 复算经营结果、权益与估值 |

完整流程含失败恢复与验表重建分支，见[工作流图](docs/估值模型工作流.mmd)。



展开查看估值假设、币种与缺失数据处理

- **P/E**：模型结合经营预测和核心同业独立给出基础倍数及理由。同业均值和中位数供对照。情景目标 P/E 等于基础倍数乘以情景系数，中性系数默认为 1，悲观和乐观分别取中性系数的 0.85 倍和 1.15 倍。
- **DCF**：显性期复用三年经营预测。企业自由现金流按经营利润扣除经营现金税、加回折旧摊销、扣除资本开支及经营营运资金增量计算。首年按财年剩余天数估算，终值采用稳态假设。工作簿提供 WACC 与永续增长率的 5 × 5 敏感性分析，DCF 结果单独列示。
- **P/B**：将普通股权益、股数和每股净资产统一到目标财年，分别展示当期与前瞻估值。同一分红方案只计入一次。
- **跨市场**：按发行人实际财年建模，区分报表币种、交易币种和每交易单位对应的普通股数。人民币、港元和美元间的换算保留汇率方向、报价日期和来源。
- **数据缺口**：程序优先使用披露值，对影响建模的缺项检索补充证据。缺失值在 JSON 中记为 `null`，历史表显示横线。关键条件不足时，先查看快照和底稿列出的缺项，再判断哪些估值结果可用。



## 快速开始

### 1. 安装依赖

以下命令在仓库根目录执行，适用于 macOS 和 Linux。项目使用 `fcntl` 管理运行锁，本地回归环境为 Python 3.14。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
cp -n .env.example .env
```

### 2. 配置模型和数据服务

完整建模需要模型网关和 Comein MCP 数据服务的访问权限。

| 服务 | 配置方式 | 用途 |
| --- | --- | --- |
| 模型网关 | 编辑根目录的 `.env`，填写 `OPENAI_API_KEY`，核对 `OPENAI_BASE_URL`、`VALUATION_MODEL` 和 `VALUATION_SPLIT_MODEL` | 选择估值流程、研究资料、选择预测方法、撰写底稿 |
| Comein MCP | 使用 `~/.cursor/mcp.json` 中的 `comein-mcp-all`，或在终端环境中设置 `VALUATION_MCP_URL` 和 `VALUATION_MCP_KEY` | 查询财报、行情、公告、研报及市场参数 |

模型配置可参考 [.env.example](.env.example)。请将密钥保存在本地。执行以下命令检查 MCP 握手和工具列表，成功时终端会显示 `ok tools=...`。

```bash
python -m valuation.comein ping
```

### 3. 运行第一家公司

以宁德时代为例，默认生成 P/E 模型并运行 DCF 交叉验证。

```bash
python -m valuation --ticker 300750.SZ --name 宁德时代
```

终端会打印 `run_id`、`run_dir` 和当前阶段。保存运行 ID，后续可以用它定位工作簿或恢复任务。

其他常用示例可按需选择一条运行。

```bash
# 普通企业，仅计算 P/E
python -m valuation --ticker 002475.SZ --name 立讯精密 --pe-only

# A 股和港股银行，自动采用 P/B
python -m valuation --ticker 600036.SH --name 招商银行
python -m valuation --ticker 00005.HK --name 汇丰控股

# 美股
python -m valuation --ticker usAAPL --name 苹果
```

## 查看结果

单次任务默认保存在 `output/runs/<run_id>/`。完成后先打开 `deliverables/`。

| 文件 | 适合查看的内容 |
| --- | --- |
| `<公司名>_估值模型.xlsx` | 总结、历史财务、经营预测、估值情景及可编辑公式 |
| `research_dossier.md` | 业务逻辑、关键假设、估值依据与风险 |
| `snapshot.json` | 供程序读取的估值结果、参数与缺项 |
| `certify.json` | 工作簿验表结论、公式引用及计算异常 |

**复核一项预测**时，可从 Excel 中的业务名称找到 `work/items/<业务名称>__<名称摘要>/`。先读 `brief.json` 了解研究依据，再看 `forecast.json` 中的方法与逐年假设。需要核对原文时，按来源记录查找 `evidence/` 下的材料。

```text
output/runs/<run_id>/
├── deliverables/             最终交付文件
├── run_state.json            当前阶段、已完成阶段与失败信息
├── facts.json                历史财务与行情
├── split_plan.json           业务分部或经营科目计划
├── work/
│   ├── items/                逐项研究简报与预测卡
│   └── runtime/              运行锁、缓存与修复记录
├── evidence/                 财报、检索与市场数据来源
└── logs/                     调用及诊断日志
```

上图列出共用文件。普通企业还会生成 `comps_spec.json` 等估值输入，金融企业可沿 `earnings.json`、`pb_forecast.json` 和 `pb_results.json` 复核利润、权益和目标价。

## 续跑与重建

将示例中的运行 ID 替换为终端打印的实际值，也可以使用运行目录的绝对路径。

```bash
RUN_ID="20261222_120000_300750.SZ"

# 中断后继续执行
python -m valuation --resume "$RUN_ID"

# 使用已有输入重新编译并验表
python -m valuation --resume "$RUN_ID" --rebuild-only

# 给已有的普通企业 P/E 任务补充 DCF
python -m valuation --resume "$RUN_ID" --with-dcf
```

- **查看进度**时读取 `run_state.json` 的 `status`、`current_stage`、`completed` 和 `current_segment`。任务失败时查看 `failure` 和 `logs/repair/`。
- **修改假设**后，重建会重新生成工作簿。请先另存 Excel 中需要保留的手工改动。P/E 重建可能联网刷新汇率，P/B 重建使用本地输入并检查研究是否变化。底稿正文需单独更新。
- **版本兼容**以当前运行格式为准。旧版单次任务和批次需要新建。

## 批量建模

批次按清单顺序执行，单家公司失败后继续下一家。可将以下内容保存为 `cases.json`，指定要运行的公司。

```json
{
  "cases": [
    {"ticker": "600036.SH", "name": "招商银行"},
    {"ticker": "00005.HK", "name": "汇丰控股"}
  ]
}
```

```bash
python -m valuation.batch --cases valuation/batch/cases.json
```

结果汇总在 `output/batches/<batch_id>/results.csv`。续跑使用终端打印的批次 ID，程序读取该批次保存的清单副本。

```bash
BATCH_ID="20261222_120000_1234abcd"
python -m valuation.batch --resume "$BATCH_ID" --retry-failed
```

省略 `--cases` 会运行仓库内的[完整行业样本清单](valuation/batch/cases.json)。

## 开发与测试

| 模块 | 职责 |
| --- | --- |
| [cli.py](valuation/cli.py) · [routing.py](valuation/routing.py) · [workflow.py](valuation/workflow.py) | 命令行、估值路由、阶段调度及恢复 |
| [comein](valuation/comein/) · [financial_data](valuation/financial_data/) | 数据接口、报表标准化与公告补证 |
| [research](valuation/research/) · [forecast](valuation/forecast/) | 业务拆分、逐项研究、收入成本预测与权益滚动 |
| [methods](valuation/methods/) | P/E、DCF 和 P/B 估值计算 |
| [report](valuation/report/) | 研究底稿、工作簿生成和验表 |
| [batch](valuation/batch/) · [tests](valuation/tests/) | 批次管理与回归测试 |

```bash
python -m valuation --help
python -m valuation.batch --help
python -m unittest discover -s valuation/tests
```

单阶段调试命令

独立运行主营业务拆分，结果写入 `output/smoke/<ticker>/`。

```bash
python -m valuation.research.split --ticker 300308 --name 中际旭创
```

对已有普通企业任务单独运行某个阶段时，按需选择下列命令。执行前确认上游文件已齐备。DCF 命令加上 `--refresh` 会重新取数并覆盖已有假设。

```bash
RUN_DIR="output/runs/20261222_120000_300750.SZ"
python -m valuation.forecast.corporate.operating_cost.write --run-dir "$RUN_DIR"
python -m valuation.methods.pe.peer_valuation.write --run-dir "$RUN_DIR"
python -m valuation.methods.dcf.write --run-dir "$RUN_DIR"
python -m valuation.report.research_dossier.write --run-dir "$RUN_DIR"
```



更多资料见 [V3 整理执行记录](docs/V3整理执行进度.md)和[历史方案索引](docs/archive/README.md)。
