# 客服多 Agent 质检

审核由 LangGraph 编排：预检 → 红线审核 → 三维并行审核 → 反思 → 汇总。

四个审核 Agent 和反思节点的模型请求统一经过独立 LiteLLM 网关，再访问配置的上游模型。批次复用运行实例，支持有界并发、分支失败隔离和按版本续跑。业务知识通过官方 MCP SDK 的标准 stdio 服务提供，默认严格模式。

```text
审核程序 / LangGraph → LiteLLM（127.0.0.1:4000）→ 配置的模型服务
专业审核 → 批次共用的 MCP 客户端 → stdio 知识服务 → 规则快照
```

## 1. 环境准备

应用和网关分别使用 Python 3.12 虚拟环境。官方 MCP SDK 需要较新的 Pydantic、AnyIO；项目 `.venv` 单独安装，避免修改全局环境。下面的命令在项目根目录的 PowerShell 执行。

```powershell
# 应用依赖：阶段 C 起使用项目环境
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt

# 网关依赖：独立环境，不影响应用环境
python -m venv gateway/.venv
.\gateway\.venv\Scripts\python.exe -m pip install -r gateway/requirements.lock.txt
```

`gateway/requirements.in` 记录顶层依赖，`gateway/requirements.lock.txt` 记录阶段 A 实际验证的版本，面向 Windows / Python 3.12。

`requirements.txt` 记录应用直接依赖及必要兼容约束，`requirements.lock.txt` 锁定完整已验证环境。`mcp==2.3.0`、`pydantic==2.14.4`、`anyio==4.16.0` 安装在应用环境；同时锁定原来可用的 LangGraph 间接依赖，避免安装到不兼容的 prebuilt 版本。网关环境保持独立。

## 2. 配置

首次配置时，从 `.env.example` 复制为 `.env`，已有 `.env` 时补充配置即可。

```dotenv
AUDIT_LLM_BASE_URL=http://127.0.0.1:4000/v1
AUDIT_LLM_API_KEY=sk-replace-with-your-local-gateway-key
AUDIT_LLM_MODEL=audit-qwen
AUDIT_LLM_CLIENT_TIMEOUT_SECONDS=120
AUDIT_KNOWLEDGE_MODE=strict
AUDIT_KNOWLEDGE_TIMEOUT_SECONDS=8

AUDIT_UPSTREAM_MODEL=dashscope/qwen-plus
DASHSCOPE_API_KEY=your-dashscope-key
DASHSCOPE_COMPAT_BASE_URL=https://dashscope.aliyuncs.com/compatible-mode/v1
```

- `AUDIT_LLM_API_KEY` 是本地网关的访问密钥，与通义密钥分开。
- 审核模块只从 `.env` 加载应用与知识配置；网关启动脚本加载供应商配置。若供应商密钥已由外部 shell 导出，子进程仍会继承该环境。
- `audit-qwen` 是应用使用的逻辑别名；实际模型由 `AUDIT_UPSTREAM_MODEL` 决定，映射位于 `gateway/config.yaml`。
- 通义配置示例为 `dashscope/qwen-plus`。本机已有配置实际是 DeepSeek，因此本次保留 `openai/deepseek-flash` 与原接口地址。`openai/` 表示使用 OpenAI 兼容协议；供应商密钥仍读取历史 `DASHSCOPE_API_KEY` 变量。修改上游时一起修改模型、地址和密钥，应用仍使用同一别名。
- `.env` 被忽略，不要提交实际密钥。启动脚本读取项目根目录 `.env`，不会覆盖已经设置的环境变量。
- 旧的 `LANGGRAPH_MODEL_ID`、`AGNO_MODEL_ID` 用于历史配置或学习示例；正式审核入口改用 `AUDIT_LLM_MODEL`。

## 3. 启动与审核

终端一，启动网关：

```powershell
.\gateway\.venv\Scripts\python.exe -m gateway.start
```

终端二，使用应用 Python 环境运行：

```powershell
# 使用内置演示对话
.\.venv\Scripts\python.exe audit_agent.py

# 审核一张自己的开发工单
.\.venv\Scripts\python.exe audit_agent.py path/to/ticket.json

# 批处理自己的开发数据
.\.venv\Scripts\python.exe batch_audit.py --input path/to/dev_tickets.json --output-dir results/dev --max-inflight 2
```

`test_data.json` 的 100 条工单保留为整体测试集，日常开发和冒烟使用单独输入。

应用客户端与网关内部供应商 SDK 关闭重复重试，由网关路由层统一处理。对超时、上游限流、内部服务错误和暂时不可用最多额外重试两次，其他类别默认不重试；路由超时为 30 秒。一次 Agent 工具循环设置有限图步数，避免无限循环。

不自动换模型或绕过网关直连。批次开始时读取网关模型信息，网关不可达或模型别名不存在时明确失败。

### 已确认的网关能力与边界

当前锁定 LiteLLM `1.111.0`。已在真实 LiteLLM 加本地模拟上游中验证以下机制：

| 能力 | 入口与范围 | 依赖及限制 |
| --- | --- | --- |
| 部署并发上限 | `litellm_params.max_parallel_requests`，按部署计数 | 本地进程内计数，超限返回限流错误；不是全局队列，也不因配置 Redis 就自动成为跨进程并发上限 |
| 部署 RPM / TPM | `litellm_params.rpm/tpm`，配合 `router_settings.optional_pre_call_checks: [enforce_model_rate_limits]` | 开源调用前检查；计数使用 RouterUsage / 缓存存储。单进程可用内存，多实例共享计数需配置 Redis 并验证生效 |
| 重试与超时 | `router_settings.num_retries/retry_policy/timeout` | 已验证临时 503/429 恢复、401 不重试、持续失败停止、工具返回后的请求超时恢复 |

当前配置只有一个物理模型部署，所有审核分支共用其额度；本地内存计数，无需 Redis 或数据库。可通过 `.env` 调整：

```dotenv
AUDIT_MAX_INFLIGHT_TICKETS=2
AUDIT_GATEWAY_MAX_PARALLEL=4
AUDIT_GATEWAY_RPM=60
AUDIT_GATEWAY_TPM=120000
```

这些是默认本地约束，不是账号真实额度。RPM / TPM 和并发上限分别生效。启动脚本把数字环境变量转换为整数配置，修改后需重启网关。关闭单部署自动冷却，避免局部限流触发整个唯一部署长时间不可用；每次请求仍有重试上限。

TPM 使用已观测用量作后续调用检查：单个请求或多个在途请求可能让已用 token 超过阈值，然后后续请求被拒绝；它不预留所有未来输出 token，不能当作精确的供应商硬上限。不同部署、别名或独立网关进程不会天然共享一个账号总额度。本轮只保证单实例单部署的本地约束；多进程或其他应用直连供应商不在计数范围内。

对应源码：LiteLLM 标签 `v1.111.0` 下的 `router_utils/client_initalization_utils.py`、`router_utils/pre_call_checks/model_rate_limit_check.py`、`redis/stores/router_usage/__init__.py` 和 `caching/dual_cache.py`。

## 4. 查看请求关联记录

默认日志：`gateway/logs/requests.jsonl`，可通过 `AUDIT_GATEWAY_LOG` 指定绝对路径。

每个事件包含：

- `run_id`：本次审核或批处理的标识。
- `ticket_id`：工单 ID；直接审核对话时为 `dialogue`。
- `branch`：`critical`、`service`、`professional`、`communication`、`reflection`。
- `logical_request_id`：一次应用模型请求的标识，Agent 的每轮模型请求不同。
- 成功事件附带网关调用 ID、模型、用量和调用耗时；失败事件附带错误类型。

日志只写标识、状态和指标，不写对话正文、工具参数或密钥。请求关联通过 HTTP 请求头传给网关，由日志回调读取，不作为模型参数传入通义。

`received` 是入口事件，`succeeded` / `failed` 是逻辑调用事件；`deployment_attempt` / `deployment_failed` 是路由层的部署尝试事件。不能把所有日志行数当作请求数。部署尝试表示路由层尝试调用上游，不保证远端接收，也不等于计费次数。读取不到同一批次的本地网关记录时，尝试次数标记为未知。

审核 JSON 的元数据包含 `run_id` 和模型网关信息；批处理中的新执行工单共用一个批次 ID。续跑读取的历史记录保留原标识。

### 工单状态与续跑

每个批次只创建一套 `AuditRuntime`，其中持有模型客户端、Agent、编译图和本地规则快照。工单使用全新的状态；`session_state` 参数用于输出本次状态快照，不作为节点恢复入口。

`execution_status` 区分 `completed`、`incomplete`、`failed`、`invalid`。红线违规是成功完成审核，分数为零；模型或工具失败则不生成有效总分，保留已成功的子审核。反思失败也标为未完成。`分支执行` 包含各分支状态、结果、耗时、错误类型和模型请求指标。

批处理保留历史 `status: success` 作为有效完成记录，其余记录使用上述失败状态。`summary.json` 同时报告各状态和本轮性能；复用结果不进入本轮调用、耗时分位数或吞吐统计。

续跑同时检查工单内容、提示词、规则快照、实际网关模型配置、程序和依赖版本。启动器给在线模型信息加入生效配置摘要，涵盖自定义 `--config` 和输出参数，剔除凭据字段；客户端从网关读取。网关无法提供该摘要时保守禁用复用，本地默认 YAML 的哈希只标为参考文件，不能冒充在线配置。只有指纹匹配且结果有效才复用。输入或配置变化、旧记录没有指纹时重新执行；覆盖前将旧记录保存在输出目录 `history/`。标准 MCP 的规则版本、服务脚本、协议和访问策略进入指纹；新服务进程 PID 不进入指纹，所以同配置新批次仍可复用有效结果。

本地规则修改后，新批次会读取新版本；已运行的 runtime 使用原快照。进程中断仍为工单级重跑，不提供节点级恢复。

## 5. 功能检查

现有检查：

```powershell
.\.venv\Scripts\python.exe -m unittest discover -v
```

正常链路冒烟：启动真实 LiteLLM、连接本机模拟上游，不调用通义、不使用 100 条测试集，结束后自动关闭本次启动的服务。

```powershell
.\.venv\Scripts\python.exe scripts/smoke_gateway.py
```

它检查普通回复、工具调用及工具结果返回、token 用量、四个审核 Agent 加反思的完整流程，以及网关日志关联。结果写入 `results/stage_a/smoke-/<本次标识>/`。

真实上游联调：先启动正常网关，再运行下列命令。使用脚本内单独编写的开发对话，产生少量付费 API 请求，不执行全量测试集。

```powershell
.\.venv\Scripts\python.exe scripts/smoke_gateway.py --live
```

真实联调结果写入 `results/stage_a/live-/<本次标识>/`。冒烟只检查功能通路，不将模拟分数或单条真实结果作为准确率、性能或稳定性结论。

阶段 B 的并发、重试、额度和续跑检查，同样只连接本地模拟上游：

```powershell
.\.venv\Scripts\python.exe scripts/check_stage_b.py
```

它包含独立开发输入、临时服务错误、限流、鉴权失败、持续失败、工具后的超时、并发 1/2/4 对照、规则快照和续跑检查。报告写入 `results/stage_b/<本次标识>/report.json`。

对自己的开发数据做真实测量，先启动网关，再执行下面的命令。每个并发设置都会重新审核整份输入，会产生模型费用：

```powershell
.\.venv\Scripts\python.exe scripts/benchmark_audit.py --input path/to/dev_tickets.json --concurrency 1 2 --repeats 1
```

每次执行都会在输出根目录创建唯一子目录；重复并发设置也使用不同的测量目录，避免测量命中历史结果。每个批次输出目录应由一个运行进程写入。

报告同时保留有效完成数量、吞吐、P50/P95、可见 token 用量和客户端最终收到的 HTTP 429 数量；网关内部重试后恢复的限流不计入客户端 429。不把模拟服务的 token 数量或耗时解释成真实模型表现。阶段 B 交付和测量说明见 [阶段 B 记录](docs/stage-b-report.md)。

## 6. 标准 MCP 知识服务

默认服务为 `mcp_knowledge_server.py`，运行时自动启动一个 stdio 子进程；不需要额外开一个服务终端。服务启动时读取规则快照，在批次结束时关闭。stdout 只用于协议消息，日志写入 stderr。SDK 使用过滤后的子进程环境，不主动向知识服务传入模型密钥。

暴露工具：`audit_knowledge_lookup(tag: str, parent_tag: str = "")`。标准工具发现提供字符串参数 schema 和结构化输出 schema，结果包括 `matched`、`rule_text`、`source`、`registry_path`、`rule_version`、`match_level`、`server_pid`。精确标签优先于父标签，再使用默认规则；无匹配是正常结果，不等于服务故障。

独立查询不需要模型网关或模型费用：

```powershell
.\.venv\Scripts\python.exe scripts/query_knowledge.py --tag 账户-登录异常 --parent-tag 账户安全
```

`--legacy` 可验证 SDK 的兼容握手模式。`mcp-client.example.json` 给出外部 MCP 主机的 stdio 连接示例；复制到具体主机时按该主机要求配置，并调整绝对路径。独立客户端从其他工作目录启动也可查询。

配置含义：

| 配置 | 默认值 | 用途 |
| --- | --- | --- |
| `AUDIT_KNOWLEDGE_MODE` | `strict` | `strict`：不可用时专业审核失败；`fallback`：传输失败可使用同版本本地快照；`local`：显式只读本地快照 |
| `AUDIT_KNOWLEDGE_TIMEOUT_SECONDS` | `8` | MCP 查询读超时；启动另有 SDK 导入和关闭余量 |
| `AUDIT_KNOWLEDGE_REGISTRY` | 项目 `tag.txt` | 规则 JSON 路径，保留旧父标签映射及结构化 tags/parent_tags/default 格式 |
| `AUDIT_KNOWLEDGE_MCP_SERVER` | 项目服务脚本 | 可指定绝对路径；批次内不自动重启服务 |
| `AUDIT_KNOWLEDGE_MCP_PYTHON` | 当前应用 Python | 服务进程使用的解释器，须安装兼容 SDK |

预取规则和专业 Agent 的知识工具共用一个 SDK Client、一个异步事件循环线程和一个服务进程；同步审核线程向该循环安全提交调用。SDK 上下文的打开与关闭都在同一任务中进行，避免跨任务关闭 AnyIO 会话。

参数错误、工具执行错误、规则文件损坏、协议或版本不匹配都不会被当作“无匹配”或静默回退。允许回退时，仅连接、会话和查询超时等传输失败可回退；本地快照须与启动时确认的规则版本一致。

`分支执行.professional.knowledge_calls` 和 `元数据.knowledge_source.actual_lookups` 记录每次真实使用的来源、匹配层级、版本和回退原因。记录不重复写规则正文；模型实际使用的规则仍进入专业审核提示词或工具结果。批次修改磁盘规则不会改变已运行的快照，新批次读取新版本。

高级用法优先通过 `AuditRuntime` 管理资源。直接调用底层 `build_customer_audit_workflow()` 时需要显式注入 `knowledge_access`，避免创建不受管理的会话；原来的单工单 `audit_ticket()`、`audit_dialogue()` 入口继续可用。

功能检查不使用真实模型：

```powershell
.\.venv\Scripts\python.exe scripts/check_stage_c.py
```

它验证独立标准客户端、匹配与版本、并发共用会话、超时、严格与回退策略、参数错误、规则损坏、服务中途退出、审核工具调用和清理。详情见 [阶段 C 记录](docs/stage-c-report.md)。

## 7. 迭代安排

- 阶段 A：模型网关接通、配置入口、请求关联及正常功能检查。
- 阶段 B：实例复用、有界工单并发、分支失败隔离、故障测试与性能测量。
- 阶段 C：标准 MCP 业务知识服务。
- 阶段 D：整体测试与项目展示。

阶段 C 已完成本地验收，完整 100 条真实回归的启动、执行和结果查看命令见 [阶段 D 测试操作说明](docs/stage-d-testing.md)。该回归由使用者手动执行，会产生模型费用。

首轮 100 条真实回归已完成，程序完成 84 条。并发拒绝、工具规则匹配和反思评分约束的证据及处理建议见 [阶段 D 分析报告](docs/stage-d-report.md)。

第二轮完成 83 条，模型请求最终 HTTP 错误为零、规则查询全部匹配，但 17 条工单输出格式无效。内部限流等待和反思消耗分析见 [第二轮回归报告](docs/stage-d-v2-report.md)。

对外提供审核接口的单体部署设计、两层并发治理、任务恢复和架构图见 [单体部署与并发治理方案](docs/monolith-deployment-plan.md)；该文档为待实施方案。

详细方案见 [项目迭代方案](docs/audit-agent-iteration-plan.md)。`learn.py`、`mcp_serve.py` 为历史学习示例，不属于阶段 A 的网关接入主链路。

## 8. 简单单体任务 API

已实现 FastAPI + SQLite 持久化队列。一个业务进程共用两个审核执行者、一个 runtime 和 MCP 会话。LiteLLM 固定一个 worker，默认同时处理四个请求、等待八个、排队超时十五秒。API 和网关是不同进程。

更新项目依赖后，先在终端一启动网关：

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\gateway\.venv\Scripts\python.exe -m gateway.start
```

终端二设置独立的审核 API 凭据并启动：

```powershell
$env:AUDIT_SERVICE_API_KEY = 'replace-with-your-independent-long-key'
.\.venv\Scripts\python.exe -m audit_api
```

也可以将该凭据写入本地 `.env`，不要使用网关管理密钥作为对外凭据。默认监听 `127.0.0.1:8000`，任务保存在 `data/audit-jobs.sqlite3`。生产部署在入口配置 HTTPS、请求大小/速率限制和进程管理；启动入口固定单 worker，不使用 reload，不再启动另一套调度进程处理相同数据库。

终端三查看就绪状态，不调用真实模型：

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health/ready
```

下面是实际提交示例，使用当前 `.env` 的上游模型，会产生 API 费用。这里只给出命令，验收脚本不执行真实调用。

```powershell
$headers = @{
  Authorization = 'Bearer replace-with-your-independent-long-key'
  'Idempotency-Key' = 'dev-ticket-001'
}
$ticketBody = @{
  ticketId = 990000001
  tag = '账户-登录异常'
  parentTag = '账户安全'
  messages = "end-user: 无法登录，怎么办？`nagent: 您好，请提供具体报错信息，我帮您排查。"
} | ConvertTo-Json
$job = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/audit-jobs -Headers $headers -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($ticketBody))
Invoke-RestMethod -Uri "http://127.0.0.1:8000/audit-jobs/$($job.job_id)" -Headers $headers
Invoke-RestMethod -Uri "http://127.0.0.1:8000/audit-jobs/$($job.job_id)/result" -Headers $headers
```

首次接收返回 202 和 job_id；相同幂等键、相同输入返回原任务，不再次执行；相同键不同输入返回 409。等待任务默认最多二十条，满时返回 503 与 Retry-After。GET 查询不会调用模型。`task_status=finished` 只表示执行结束，还要看 `audit_status` 是否 completed；未完成审核不会生成正常总分。

重启保留已完成结果，同版本等待任务可恢复；旧 running 标记 interrupted，结果未知，不自动重跑。改了程序、规则或模型配置，旧排队任务也不会静默按新版本执行。API 目前支持一个受信任调用方，其稳定身份由 `AUDIT_SERVICE_CALLER_ID` 指定（默认 `default`）；更换 API 密钥时保持该 ID 不变，历史结果与幂等记录仍可用。第一版没有多用户登录系统，审核执行者仅允许配置为一或二。

免费本地功能验收：

```powershell
.\.venv\Scripts\python.exe scripts/check_monolith.py
```

脚本启动独立端口上的真实 LiteLLM/MCP，模型用本机模拟服务，检查过载、并发、幂等、持久化、恢复和正常审核。报告写入 `results/monolith/<本次标识>/report.json`。实现与边界见 [简单单体验收记录](docs/simple-monolith-report.md)。
