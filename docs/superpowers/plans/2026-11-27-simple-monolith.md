# 简单单体审核服务 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 实现已确认的 SQLite 单实例方案，以本地功能验收判断是否需要更换队列方案。

**Architecture:** 一个 FastAPI worker、SQLite 任务与结果事实源、两个固定审核执行者、共享 AuditRuntime。LiteLLM 显式单 worker，准入执行 4、等待 8、排队超时 15 秒。

**Tech Stack:** Python 3.12、FastAPI、sqlite3、LangGraph、LiteLLM 1.111.0、官方 MCP SDK。

**Spec:** docs/monolith-deployment-plan.md

## Global Constraints

- 保留现有修改与历史测量，不提交或覆盖用户已有工作。
- 用户已选择简单版本并要求实施；当前目录内执行，不再次请求设计或执行方式确认。
- 用户要求少量功能验收，使用集中本地检查，不扩展防御性测试矩阵。
- 不自动调用真实模型，不将 100 条测试集用于开发模型调用。
- 模型结构化能力仅通过本地模拟验证集成，真实上游能力不能伪称通过。

## Review Focus

- 并发提交不能超过等待容量，重复幂等提交不得重复执行。
- 同一数据库不能启动两个活动调度实例，重启不能误重跑未知执行。
- 结果保存失败不能伪造成功；查询需验证调用方。
- 严格 MCP 启动失败不应处于 ready 状态；关闭必须先等待执行者再关闭 runtime。
- 评分子项约束、反思替换与专业工具上下文不得跨工单串用。

### Task 1: 网关准入和审核质量修复

Files: gateway/config.yaml、gateway/start.py、audit_execution.py、audit_agent.py、audit_runtime.py、scripts/smoke_gateway.py、scripts/check_stage_c.py。

- [x] 为已知 3/5 违规和丢失父标签准备必要功能检查，观察当前行为失败。
- [x] 启用原生准入并固定一个网关 worker，复用现有模拟上游启动器验证。
- [x] 确定性校验每个维度完整字段、分值与加总，反思仅应用有效替换；保留无效原始输出。
- [x] 为反思提供原评分规则；专业工具从本工单上下文取标签，保留 MCP 通用参数接口。
- [x] JSON 对象模式与现有工具链兼容，保留结构化校验，不擅自修复正文引号。

### Task 2: SQLite JobStore

Files: job_store.py。

Interfaces: JobStore(path, max_queued=20, queue_ttl=600); submit(caller_id,key,ticket,configuration)->(job,reused); claim(generation,configuration)->job|None; finish(job_id,result); fail(job_id,error); get(job_id,caller_id); recover(configuration); counts().

- [x] 先运行提交/领取/结束/并发容量功能检查，确认缺少模块时失败。
- [x] 实现短事务、WAL/FULL、2 秒 busy_timeout、唯一幂等键、UUID job_id。
- [x] 同事务保存结果与终态；queued 过期或版本变化处理，running 只标记中断、不自动重跑。

### Task 3: 调度与 API

Files: job_scheduler.py、audit_api.py、service_config.py、requirements.txt、requirements.lock.txt、.gitignore。

Interfaces: JobScheduler(store,runtime,workers=2).start/stop/ready/submit；create_app(settings=None,runtime_factory=None)；python -m audit_api。

- [x] 在集中检查中增加提交查询、幂等、过载和服务重启验收。
- [x] 复用一个 runtime，固定线程每次领取一条，支持依赖未就绪暂停领取，正常停机先回收执行线程。
- [x] SQLite 数据库旁持有进程级文件锁，禁止第二个实例启动同一队列；Windows 使用原生文件锁。
- [x] FastAPI lifespan 管理资源；API 独立凭据、必填幂等键、请求体大小限制、查询归属校验。
- [x] 入口单 worker，支持数据路径、容量参数与密钥环境变量；不在每个请求创建审核池。

### Task 4: 验收与文档

Files: scripts/check_monolith.py、README.md、.env.example、docs/simple-monolith-report.md、docs/monolith-deployment-plan.md。

- [x] 本地真实 LiteLLM/MCP + 模拟模型验证请求并发、业务并发、队列满、重复提交、结果持久化和恢复。
- [x] 运行现有根目录检查、B/C 回归与 pip check，必要时仅对新失败定位修复。
- [x] 一次独立整体代码复核，修复重要问题；记录结果、启动命令、边界与真实模型尚未验证项。

执行记录：results/monolith/progress.md。产品代码之外保留验收报告，不自动启动公网服务或付费回归。
