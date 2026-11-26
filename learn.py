"""
learn.py —— Agno 学习示例

内容概览：
1) 构建 Agent
2) 工具调用（Tool calling）
3) MCP 桥接（HTTP 模拟网关 / 可选 stdio）
4) Skills 模式（可复用能力说明）

用法：
    python audit_service/learn.py --demo basic
    python audit_service/learn.py --demo tools
    python audit_service/learn.py --demo mcp
    python audit_service/learn.py --demo skills
    python audit_service/learn.py --demo all

MCP 方式 A —— 简易 HTTP 网关（先起 mcp_mock_gateway.py，默认端口 8765）:
    python audit_service/mcp_mock_gateway.py
    export MCP_GATEWAY_URL=http://127.0.0.1:8765/mcp/call   # 可选，与默认一致时可不设
    python audit_service/learn.py --demo mcp

MCP 方式 B —— 官方 MCP stdio（需 pip install mcp，Python 3.10+）:
    export MCP_USE_STDIO=1
    python audit_service/learn.py --demo mcp
    # 冒烟: python audit_service/mcp_stdio_bridge.py

环境变量（可选）:
    DASHSCOPE_API_KEY
    OPENAI_API_KEY
    AGNO_MODEL_ID（默认: qwen-plus）
    DASHSCOPE_COMPAT_BASE_URL（默认:
      https://dashscope.aliyuncs.com/compatible-mode/v1）
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional

from agno.agent import Agent
from agno.models.openai import OpenAIChat
from openai import OpenAI

from env_config import load_env

load_env()

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL_ID = "qwen-plus"
_DASHSCOPE_OPENAI_ROLE_MAP = {
    "system": "system",
    "user": "user",
    "assistant": "assistant",
    "tool": "tool",
    # DashScope 兼容接口不接受 `developer`；将 Agno/OpenAI 新角色映射为 assistant。
    "model": "assistant",
}

def _get_api_key() -> Optional[str]:
    # 优先读取 DashScope 变量，兼容已有 OpenAI 变量名作为兜底。
    return os.getenv("DASHSCOPE_API_KEY") or os.getenv("OPENAI_API_KEY")

def _build_model() -> OpenAIChat:
    """构造 Agno 使用的 OpenAI 兼容客户端；未配置密钥时后续调用会失败。"""
    # 这里统一封装模型初始化，避免每个 demo 重复写配置逻辑。
    api_key = _get_api_key()
    base_url = os.getenv("DASHSCOPE_COMPAT_BASE_URL", DEFAULT_BASE_URL)
    model_id = os.getenv("AGNO_MODEL_ID", DEFAULT_MODEL_ID)
    client = OpenAI(api_key=api_key, base_url=base_url) if api_key else None
    return OpenAIChat(
        id=model_id,
        client=client,
        role_map=dict(_DASHSCOPE_OPENAI_ROLE_MAP),
    )

def _safe_print_result(title: str, result: Any) -> None:
    # 统一输出格式，便于对比不同 demo 的运行结果。
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)
    if hasattr(result, "content"):
        print(getattr(result, "content"))
    else:
        print(result)

def demo_build_basic_agent() -> None:
    """示例 1：最小 Agent + 单次对话。"""
    # 最小可用 Agent：name + model + instructions 即可启动。
    agent = Agent(
        name="basic_agent_demo",
        model=_build_model(),
        instructions=(
            "你是一个简洁的助手。"
            "请用恰好 3 条要点回答，每条不超过 20 个英文单词或等价长度中文。"
        ),
        markdown=True,
    )
    try:
        # run() 接收一段用户输入，返回 RunOutput（通常包含 content）。
        result = agent.run("什么是 AI Agent？请用初学者能懂的方式解释。")
        _safe_print_result("示例 1 - 构建 Agent", result)
    except Exception as exc:  # noqa: BLE001
        _safe_print_result(
            "示例 1 - 构建 Agent（失败，多为未配置 API 密钥）",
            f"错误: {exc}",
        )

# ----------------------------- 工具调用示例 -----------------------------

FAKE_ORDER_DB = {
    "A1001": {"status": "shipping", "eta_days": 2},
    "A1002": {"status": "delivered", "eta_days": 0},
    "A1003": {"status": "refunded", "eta_days": 0},
}

def tool_get_order_status(order_id: str) -> str:
    """根据订单号查询订单状态。"""
    # Tool 返回字符串最稳妥；JSON 字符串便于模型结构化读取。
    row = FAKE_ORDER_DB.get(order_id)
    if not row:
        return json.dumps(
            {"ok": False, "message": f"未找到订单 order_id={order_id}"},
            ensure_ascii=False,
        )
    return json.dumps({"ok": True, "order_id": order_id, **row}, ensure_ascii=False)

def tool_calculate_discount(user_level: str, original_price: float) -> str:
    """按用户等级计算折扣价。"""
    # 这里故意做简单规则，强调“函数可被 Agent 当作工具调用”。
    ratio = {"normal": 0.98, "vip": 0.9, "svip": 0.8}.get(user_level.lower(), 1.0)
    final_price = round(original_price * ratio, 2)
    return json.dumps(
        {
            "ok": True,
            "user_level": user_level,
            "original_price": original_price,
            "discount_ratio": ratio,
            "final_price": final_price,
        },
        ensure_ascii=False,
    )

def demo_tool_calling() -> None:
    """示例 2：将 Python 函数注册为工具，由模型按需 function calling。"""
    # 关键点：把 Python 函数放进 tools，模型就能按需 function calling。
    agent = Agent(
        name="tool_call_agent_demo",
        model=_build_model(),
        instructions=(
            "你可以调用工具来精确作答。"
            "若问题涉及订单或折扣，请先调用相应工具再总结回答。"
        ),
        tools=[tool_get_order_status, tool_calculate_discount],
        markdown=True,
    )
    prompt = (
        "用户等级为 vip，原价 300。"
        "同时查询订单 A1001 的状态。"
        "请用简短中文合并回答。"
    )
    try:
        result = agent.run(prompt)
        _safe_print_result("示例 2 - 工具调用", result)
    except Exception as exc:  # noqa: BLE001
        _safe_print_result(
            "示例 2 - 工具调用（失败，多为未配置 API 密钥）",
            f"错误: {exc}",
        )

# ------------------------------- MCP 桥接示例 ----------------------------

def _mcp_http_call(
    endpoint: str,
    tool_name: str,
    arguments: Dict[str, Any],
    timeout_sec: int,
) -> str:
    """POST JSON 到网关；返回响应体字符串（或错误 JSON）。"""
    req_body = json.dumps(
        {"tool_name": tool_name, "arguments": arguments},
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=req_body,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return resp.read().decode("utf-8")
    except urllib.error.URLError as exc:
        return json.dumps(
            {
                "ok": False,
                "message": "MCP 调用失败。请确认 mcp_mock_gateway.py 是否在本 URL 运行？",
                "error": str(exc),
                "tool_name": tool_name,
            },
            ensure_ascii=False,
        )

def make_mcp_knowledge_search_tool(
    endpoint: str,
    timeout_sec: int = 10,
) -> Callable[[str], str]:
    """
    生成可被 Agno 注册的「普通函数」工具。

    Agno 会从函数的 __name__ / docstring 生成 schema；可调用类实例没有 __name__ 会注册失败。
    """

    def knowledge_search_via_mcp(query: str) -> str:
        """通过 MCP 网关检索内部知识库（退换货政策、物流时效等），query 用自然语言即可。"""
        return _mcp_http_call(
            endpoint,
            "knowledge.search",
            {"query": query},
            timeout_sec,
        )

    return knowledge_search_via_mcp

def demo_mcp_bridge() -> None:
    """示例 3：MCP 联调。
    - 默认：HTTP 模拟网关（mcp_mock_gateway.py，端口 8765）
    - MCP_USE_STDIO=1：官方 MCP stdio + mcp_invoke_tool（mcp_stdio_bridge.py）
    """
    use_stdio = os.getenv("MCP_USE_STDIO", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )

    if use_stdio:
        try:
            from mcp_stdio_bridge import (
                make_stdio_invoke_tool,
                mcp_list_tool_names_stdio_sync,
                mcp_sdk_available,
                mcp_sdk_install_hint,
                resolve_stdio_server_params,
            )
        except ImportError as exc:
            _safe_print_result(
                "示例 3 - MCP（stdio）",
                f"无法导入 mcp_stdio_bridge: {exc}",
            )
            return

        if not mcp_sdk_available():
            _safe_print_result("示例 3 - MCP（stdio）", mcp_sdk_install_hint())
            return

        try:
            cmd, argv = resolve_stdio_server_params()
        except (ValueError, json.JSONDecodeError) as exc:
            _safe_print_result(
                "示例 3 - MCP（stdio）",
                f"解析 MCP stdio 启动参数失败: {exc}",
            )
            return

        try:
            tool_names = mcp_list_tool_names_stdio_sync(cmd, argv)
            names_line = ", ".join(tool_names) if tool_names else "（服务端未返回工具列表）"
        except Exception as exc:  # noqa: BLE001
            names_line = f"（list_tools 失败: {exc}）"

        invoke = make_stdio_invoke_tool(cmd, argv)
        agent = Agent(
            name="mcp_stdio_bridge_demo",
            model=_build_model(),
            instructions=(
                "你已通过 stdio 连接到真实 MCP 服务。"
                "请使用工具 `mcp_invoke_tool`：传入正确的 tool_name 与 arguments_json"
                "（arguments_json 必须是 JSON 对象字符串，例如 '{\"a\":2,\"b\":3}'）。"
                f"服务端报告的工具名列表：{names_line}。"
                "若调用失败，请简要说明原因。"
            ),
            tools=[invoke],
            markdown=True,
        )
        user_msg = os.getenv(
            "MCP_DEMO_USER_MSG",
            (
                "仅通过 MCP 完成：先调用工具 `add`，arguments_json 为 '{\"a\":21,\"b\":21}'；"
                "再调用 `echo`，arguments_json 为 '{\"message\":\"hello-mcp\"}'。"
                "最后用中文简要汇总两次调用的结果。"
            ),
        )
        title = "示例 3 - MCP（stdio / 通用）"
    else:
        endpoint = os.getenv(
            "MCP_GATEWAY_URL",
            "http://127.0.0.1:8765/mcp/call",
        )
        mcp_search_tool = make_mcp_knowledge_search_tool(endpoint)
        agent = Agent(
            name="mcp_bridge_agent_demo",
            model=_build_model(),
            instructions=(
                "你必须先调用工具 `knowledge_search_via_mcp` 获取退换货政策原文，"
                "再作答；回答必须仅基于工具返回内容，用两条简短中文要点概括。"
            ),
            tools=[mcp_search_tool],
            markdown=True,
        )
        user_msg = "查询商品退换货政策，并用两条中文要点概括。"
        title = "示例 3 - MCP（HTTP 模拟网关）"

    try:
        result = agent.run(user_msg)
        _safe_print_result(title, result)
    except Exception as exc:  # noqa: BLE001
        _safe_print_result(
            f"{title}（失败，多为未配置 API 密钥或 MCP 服务未启动）",
            f"错误: {exc}",
        )

# -------------------------------- Skills 示例 -------------------------------

SKILL_REGISTRY: Dict[str, Dict[str, str]] = {
    "audit_redline_skill": {
        "description": "从对话中识别是否触碰红线。",
        "instruction": (
            "检查威胁、辱骂、违规承诺、推诿甩锅等。"
            "输出 JSON，包含字段 `hit`（是否命中）与 `evidence`（依据）。"
        ),
    },
    "service_quality_skill": {
        "description": "对服务流程质量打分。",
        "instruction": (
            "从问候、共情、可执行性、闭环收尾等维度评估。"
            "返回 0–100 分及简短理由。"
        ),
    },
}

def skill_get_instruction(skill_name: str) -> str:
    """本地技能加载器；生产环境可改为读文件或数据库。"""
    # 这里用内存字典模拟“技能库”；生产可改成文件、数据库或配置中心。
    skill = SKILL_REGISTRY.get(skill_name)
    if not skill:
        return f"未找到技能 `{skill_name}`。"
    return (
        f"技能: {skill_name}\n"
        f"说明: {skill['description']}\n"
        f"执行要求: {skill['instruction']}"
    )

def demo_skills_pattern() -> None:
    """示例 4：将多条技能说明拼入系统指令。"""
    # 技能本质是“可复用指令块”，按场景组合进系统指令即可。
    selected = ["audit_redline_skill", "service_quality_skill"]
    skill_text = "\n\n".join(skill_get_instruction(x) for x in selected)
    instructions = (
        "你是客服质检助手。\n"
        "评估对话时请遵循下列可复用技能：\n\n"
        f"{skill_text}\n\n"
        "最终输出必须是严格 JSON。"
    )
    agent = Agent(
        name="skills_agent_demo",
        model=_build_model(),
        instructions=instructions,
        markdown=True,
    )
    sample = (
        "agent: 您好，请问有什么可以帮您？\n"
        "user: 我的订单一直不到\n"
        "agent: 非常抱歉让您久等了，我马上为您核实，约两分钟内回复进度。"
    )
    try:
        result = agent.run(f"请评估下列对话：\n{sample}")
        _safe_print_result("示例 4 - Skills 模式", result)
    except Exception as exc:  # noqa: BLE001
        _safe_print_result(
            "示例 4 - Skills 模式（失败，多为未配置 API 密钥）",
            f"错误: {exc}",
        )

def run_demo(demo: str) -> None:
    # 允许分模块学习，也可以 all 一次性串行跑完。
    if demo in ("basic", "all"):
        demo_build_basic_agent()
    if demo in ("tools", "all"):
        demo_tool_calling()
    if demo in ("mcp", "all"):
        demo_mcp_bridge()
    if demo in ("skills", "all"):
        demo_skills_pattern()

def main() -> None:
    # 命令行入口，默认跑 all，方便首次体验。
    parser = argparse.ArgumentParser(description="Agno 学习示例脚本。")
    parser.add_argument(
        "--demo",
        choices=["basic", "tools", "mcp", "skills", "all"],
        default="all",
        help="选择运行的示例：basic / tools / mcp / skills / all。",
    )
    args = parser.parse_args()
    run_demo(args.demo)

if __name__ == "__main__":
    main()
