# 阶段 D：完整测试操作说明

阶段 C 的本地功能验收已通过。本文提供真实模型回归的运行方式，由你自行执行。首轮 100 条回归已完成，程序完成率为 84%，具体问题与测量边界见 [阶段 D 分析报告](stage-d-report.md)。以下命令用于执行新的付费测量，不是查看已有结果。

## 这次测什么

固定现有规则、提示词、模型和网关配置，完整运行 `test_data.json` 一轮，工单并发为 2。先确认真实完成率、耗时、请求量和 token 消耗，再检查失败及异常案例。第一轮不自动增加并发对照或重复次数。

当前配置上游是 DeepSeek；`audit-qwen` 是历史逻辑别名。运行会将工单、提示词及相关规则发给 `.env` 配置的上游并产生费用。现有脚本没有人民币硬预算控制，不把网关的 RPM/TPM 限制解释为费用上限。

已完成只读输入检查：100 条、100 个唯一数字 ID、100 条非空对话。输入 SHA256：

`4235ff25bf3b828bee04197f49e0e3b2b532c26067637fb92d09a29a718d7350`

如果文件发生变化，以实际运行文件为准；每条结果还保存输入与配置共同计算的指纹。

## 启动与运行

在项目根目录 `D:\audit_agent` 打开两个 PowerShell 终端。沿用已配置好的 `.env`；应用和网关依赖分别安装在 `.venv`、`gateway/.venv`。不要同时启动两个监听 4000 端口的网关。

终端一，启动网关并保持运行：

```powershell
Set-Location D:\audit_agent
.\gateway\.venv\Scripts\python.exe -m gateway.start
```

终端二，先确认知识服务可独立查询，不消耗模型额度：

```powershell
Set-Location D:\audit_agent
.\.venv\Scripts\python.exe scripts/query_knowledge.py --tag 账户-登录异常 --parent-tag 账户安全
```

然后执行完整回归。以下命令只包含一个并发设置和一轮，不会因为脚本默认的 `1 2 4` 而重复跑三遍：

```powershell
$env:AUDIT_KNOWLEDGE_MODE = 'strict'
.\.venv\Scripts\python.exe scripts/benchmark_audit.py --input .\test_data.json --concurrency 2 --repeats 1 --output-dir .\results\stage_d
```

MCP 服务由应用自动启动和关闭。终端会逐条输出工单状态，最后输出报告路径。每次执行都会创建唯一目录，避免混入旧缓存。一次逻辑请求在网关内仍可能发生有上限的重试，并不保证每条工单只请求一次模型。

不要直接重复执行测量命令来“继续”，它会新建目录并重新审核全部输入。需要续跑时，使用原批次目录：

```powershell
# 替换为实际产生的目录，只用于继续同一批次。
.\.venv\Scripts\python.exe batch_audit.py --input .\test_data.json --output-dir .\results\stage_d\实际标识\repeat-1-trial-1-workers-2 --max-inflight 2
```

续跑保留同指纹的有效成功结果；失败、无效或指纹变化的记录重新执行。续跑数据包含复用结果，应单独说明；原来外层的 `report.json` 不会被续跑命令更新，查看批次内新生成的 `summary.json`。

## 去哪里看结果

```text
results/stage_d/<本次标识>/
  report.json                         # 本轮性能摘要
  repeat-1-trial-1-workers-2/
    run_manifest.json                 # 规则、提示词、代码、依赖和在线网关配置摘要
    summary.json                      # 完整状态统计及每条工单索引
    ticket_<ID>.json                  # 单条结果、输入配置指纹、分支与调用记录
```

`gateway/logs/requests.jsonl` 保存请求关联记录，按批次 `run_id`、工单、分支和请求 ID 查找。若自定义过 `AUDIT_GATEWAY_LOG`，查看对应路径。

在终端二运行以下命令，可查看最近一次测量的完整汇总：

```powershell
$stageDRun = Get-ChildItem .\results\stage_d -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
$stageDSummary = Get-Content -LiteralPath (Join-Path $stageDRun.FullName 'repeat-1-trial-1-workers-2/summary.json') -Raw | ConvertFrom-Json
$stageDSummary | Select-Object total, completed, incomplete, failed, invalid_results, remaining
$stageDSummary.performance | Format-List
$stageDSummary.tickets | Where-Object status -ne 'success' | Format-Table ticketId, status, elapsed_seconds, file
```

## 怎么判断结果

| 看什么 | 怎么解释 |
| --- | --- |
| `completed` / `incomplete` / `failed` / `invalid_results` | 成功、部分完成、执行失败、输出结构无效；红线命中是业务完成，不是运行失败 |
| `remaining` | 正常结束应为 0；先排除漏跑再讨论成功率 |
| `newly_completed` / `batch_elapsed_seconds` | 本次新执行的有效吞吐，不混入缓存复用 |
| `p50_seconds` / `p95_seconds` | 本次新执行工单的端到端耗时，包含失败工单，需连同成功率看 |
| `model_request_count` / `upstream_attempt_count` | 逻辑模型请求与已采集的上游尝试，未知值不填成 0 |
| `client_http_rate_limit_count` / `http_error_count` | 客户端最终看到的 HTTP 错误，不包含已被网关重试恢复的全部上游错误 |
| `total_tokens` / `usage_known_requests` | 客户端可见消耗；失败的上游也可能计费，不等同供应商账单 |
| `knowledge_calls` / `actual_lookups` | 严格模式下实际走 MCP、使用的规则版本、是否失败 |

遇到异常，先打开对应工单的 `分支执行`，沿 `model_calls.logical_request_id` 查看网关记录。规则未匹配、服务不可达和模型判定扣分是不同情况，分别记录原因。输出分数异常时人工查看对话、规则和模型理由，不只看总分。

这一轮没有人工标准答案，因此可以报告完成率和执行表现，不能由此声称准确率提升。若后续比较并发 1/2/4，需在相同输入、规则和模型条件下另开测量，并明确会再次产生整轮费用。

## 展示架构和填写报告

```mermaid
flowchart LR
    Input[100 条测试工单] --> Batch[有界批量调度]
    Batch --> Graph[LangGraph 多维审核与反思]
    Graph --> Gateway[LiteLLM 请求重试和访问限制]
    Gateway --> Model[配置的模型上游]
    Graph --> Client[批次共用 MCP 会话]
    Client --> Knowledge[stdio 知识服务与规则快照]
    Batch --> Results[逐条落盘与完整状态统计]
    Gateway --> Logs[关联请求与上游尝试记录]
```

完成后，记录实际模型、配置指纹、完成/失败数量、吞吐、P50/P95、逻辑请求/上游尝试、可见 token，并选取失败或异常案例解释。阶段 B 的模拟并发对照可证明调度与限流行为；不要将模拟耗时和这一轮真实模型耗时直接解释成优化倍数。阶段 D 的真实回归和报告结论需等实际运行后填写。
