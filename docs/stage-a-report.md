# 阶段 A 交付记录

日期：2026-11-26。

## 已交付

- LiteLLM `1.111.0` 独立虚拟环境、完整依赖锁定、网关配置与本机启动入口。
- 审核程序通过 `AUDIT_LLM_*` 配置访问网关；四个 Agent 与反思共用网关入口，客户端不重复重试。
- 网关日志记录批次、工单、分支、逻辑请求、调用结果、耗时及 token 用量，不记录对话正文或密钥。
- 批处理新执行工单使用同一个 `run_id`，审核结果元数据可关联到网关日志。
- `.env.example`、应用依赖和 README 启动 / 检查说明。
- 可复用的正常功能冒烟脚本，不读取 `test_data.json`。

现有配置实际使用 DeepSeek `deepseek-flash`，地址为 `https://api.deepseek.com`，凭据沿用历史 `DASHSCOPE_API_KEY` 名称。本次保留此上游，通过 LiteLLM 的 OpenAI 兼容提供商接入；没有静默切换到通义。通义配置仍作为示例提供。

## 功能检查结果

| 检查 | 结果 |
| --- | --- |
| 现有 `unittest` 检查 | 9 项通过 |
| 网关环境 `pip check` | 无依赖冲突 |
| Python 修改文件语法检查 | 通过 |
| 真实 LiteLLM + 本地模拟模型 | 8 次成功模型调用；普通回复、工具调用、四维审核、反思、用量及日志关联通过 |
| 真实 LiteLLM + 当前真实上游 | 9 次成功模型调用；相同功能检查通过 |
| 应用导入及配置加载 | 不从项目 `.env` 导入供应商密钥 |
| 网关重试配置 | 字段与锁定 SDK 的 `RetryPolicy` 定义一致 |

本地模拟检查使用完整审核提示词和单独开发工单；模拟分数只证明代码路径完成。真实上游检查同样只使用脚本内开发对话，不构成准确率或稳定性结论。

最终模拟报告：`results/stage_a/smoke-/6380294f859a4610ad714020ccbf440a/report.json`。

真实上游报告：`results/stage_a/live-/123102f86e9c497685387831d093a3a8/report.json`。

网关真实调用日志：`gateway/logs/requests.jsonl`。结果目录与日志均已忽略，不提交实际运行数据。

## 检查方式

```powershell
python -m unittest discover -v
.\gateway\.venv\Scripts\python.exe -m pip check
python scripts/smoke_gateway.py
```

真实联调需在另一终端先启动网关：

```powershell
.\gateway\.venv\Scripts\python.exe -m gateway.start
```

```powershell
python scripts/smoke_gateway.py --live
```

最后一条命令会产生真实模型 API 费用。100 条测试集本轮未做全量模型审核、未修改。

Codex Windows 沙箱会阻塞 asyncio 创建本地回环连接，导致网关启动等待；检查在获准的沙箱外完成。普通本机 PowerShell 按 README 启动即可，不需要在产品代码中绕过沙箱限制。

## 复核与实施取舍

- 项目当前不是 Git 仓库，因此直接在工作目录修改；原核心文件副本保存在 `results/stage_a/baseline/`。
- 按用户要求，主要采用正常功能检查，未增加大量防御性测试。
- 完成一次只读代码复核，并处理两个重要问题：应用配置按需加载、补充锁定版网关的限流能力与依赖说明。
- 请求重试采用锁定 SDK 支持的错误类别白名单，其他错误默认不重试。尚未通过故障注入验证所有错误行为。

## 后续阶段

阶段 B 再实现实例复用、有界工单并发、实际额度约束、部分失败保存、版本匹配续跑和故障注入。阶段 C 接入标准 MCP，阶段 D 使用完整测试集做整体回归。

本阶段没有实现分布式限流、节点级持久化恢复或模型自动切换。网关只处理模型请求，不能替代 LangGraph 的工单状态管理。
