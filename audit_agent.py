"""
客服多 Agent 审核（LangGraph）

编排方式：
0. preflight：确定性调用审核工具链，结果写入 state
1. critical：调用主控 React Agent（prompt_critical + 工具）
2. 条件路由：仅当主控「总体结果.是否触犯」明确为「否」时，进入 parallel_dims
3. parallel_dims：线程池并行调用服务流程 / 专业服务 / 沟通规范三个 React Agent
4. reflect（可选）：对三项子结果做一致性反思 / 修订（默认开启）
5. merge：汇总输出 JSON（含预检、反思与各 Agent 工具调用摘要）

专业知识：`prompt_profeional` 中 `{tag_label}` + `{knowledge}` 通过批次共用的标准 MCP stdio 服务
调用 `audit_knowledge_lookup`；默认严格模式不静默回退；配置 fallback 模式时，传输失败可回退本地 `tag.txt`
（或环境变量 `AUDIT_KNOWLEDGE_REGISTRY`）。专业服务 Agent 另绑定
`audit_fetch_professional_knowledge` 工具便于 ReAct 二次检索。
工单 JSON：支持 `52150.json` 形态（messages / comments / tag / parentTag / ticketId）。

工具分为两类：
- 预检流水线：工作流第一步用 Python 直接调用，不消耗模型 tool 轮次
- Agent 绑定 tools：模型按需 tool calling；工具轨迹从 LangGraph 消息序列抽取写入 state
"""

from __future__ import annotations

import ast
import json
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple, TypedDict
from uuid import uuid4

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain.agents import create_agent
from langchain_openai import ChatOpenAI
from langgraph.graph import END, START, StateGraph

from audit_llm import gateway_http_client, get_llm_settings
from audit_execution import DIMENSIONS, execute_branch, merge_execution, skipped, valid_branch

_professional_context = ContextVar("audit_professional_ticket", default=None)


_TOOL_USAGE_HINT = (
    "\n\n（系统提示：若需要量化依据，可调用已提供的工具函数；"
    "工具结果仅作辅助，最终仍须按本任务要求输出 JSON。）"
)

# ---------------------------------------------------------------------------
# 审核工具（供预检流水线与 Agent.tools 共用；docstring 会进入模型 function schema）
# ---------------------------------------------------------------------------

_ROLE_LINE = re.compile(
    r"^\s*(?P<role>system|agent|客服|end-user|用户|customer|user)\s*:\s*(?P<body>.*)\s*$",
    re.IGNORECASE,
)

_REDLINE_PATTERNS: List[Tuple[str, str]] = [
    ("威胁恐吓", r"拉黑|弄死你|报警抓你|等着瞧"),
    ("辱骂贬损", r"白痴|脑残|废物|滚\b|闭嘴"),
    ("推诿甩锅", r"不关我事|找别人|自己看公告|别烦"),
    ("承诺违规", r"保证赚钱|稳赚|内幕|百分百到账"),
]

def audit_count_dialogue_turns(dialogue_text: str) -> str:
    """统计非空行数、可识别角色行数，以及按角色计数（辅助判断对话是否过短或结构异常）。"""
    lines = [ln.strip() for ln in (dialogue_text or "").splitlines() if ln.strip()]
    by_role: Dict[str, int] = {}
    recognized = 0
    for ln in lines:
        m = _ROLE_LINE.match(ln)
        if m:
            recognized += 1
            r = m.group("role").lower()
            if r in ("end-user", "用户", "customer", "user"):
                key = "user"
            elif r in ("agent", "客服"):
                key = "agent"
            else:
                key = "system"
            by_role[key] = by_role.get(key, 0) + 1
    payload = {
        "非空行数": len(lines),
        "可解析角色行数": recognized,
        "按角色计数": by_role,
    }
    return json.dumps(payload, ensure_ascii=False)

def audit_scan_redline_lexicon(dialogue_text: str) -> str:
    """扫描对话中与威胁、辱骂、推诿、违规承诺等相关的关键词命中（仅辅助，最终裁决以质检标准为准）。"""
    text = dialogue_text or ""
    hits: List[Dict[str, str]] = []
    for label, pat in _REDLINE_PATTERNS:
        if re.search(pat, text):
            hits.append({"类别": label, "模式": pat})
    return json.dumps({"命中条数": len(hits), "命中摘要": hits}, ensure_ascii=False)

def audit_extract_role_stats(dialogue_text: str) -> str:
    """按角色汇总发言条数与平均字符长度（用于专业性与响应充分性辅助判断）。"""
    lines = [ln.strip() for ln in (dialogue_text or "").splitlines() if ln.strip()]
    stats: Dict[str, Dict[str, Any]] = {}
    for ln in lines:
        m = _ROLE_LINE.match(ln)
        if not m:
            continue
        body = m.group("body") or ""
        r = m.group("role").lower()
        key = "user" if r in ("end-user", "用户", "customer", "user") else (
            "agent" if r in ("agent", "客服") else "system"
        )
        if key not in stats:
            stats[key] = {"条数": 0, "总字符": 0}
        stats[key]["条数"] += 1
        stats[key]["总字符"] += len(body)
    for v in stats.values():
        n = max(v["条数"], 1)
        v["平均字符"] = round(v["总字符"] / n, 2)
    return json.dumps({"角色统计": stats}, ensure_ascii=False)

def audit_check_greeting_closing(dialogue_text: str) -> str:
    """粗检客服侧首条是否含问候、末条是否含致谢/祝好等服务闭环信号（启发式，非唯一标准）。"""
    agent_lines: List[str] = []
    for ln in (dialogue_text or "").splitlines():
        m = _ROLE_LINE.match(ln.strip())
        if m and m.group("role").lower() in ("agent", "客服"):
            agent_lines.append(m.group("body") or "")
    if not agent_lines:
        return json.dumps({"客服发言数": 0, "问候": False, "收尾": False}, ensure_ascii=False)
    first, last = agent_lines[0], agent_lines[-1]
    greet = bool(re.search(r"您好|你好|欢迎|感谢联系", first))
    closing = bool(re.search(r"感谢|祝您|再见|愉快|还有其他", last))
    return json.dumps(
        {"客服发言数": len(agent_lines), "首条疑似问候": greet, "末条疑似收尾": closing},
        ensure_ascii=False,
    )

def audit_merge_preflight_signals(dialogue_text: str) -> str:
    """一次性合并轮次统计、红线词扫描、角色统计、问候收尾检查（减少模型多次 tool 调用）。"""
    merged = {
        "轮次": json.loads(audit_count_dialogue_turns(dialogue_text)),
        "红线词扫描": json.loads(audit_scan_redline_lexicon(dialogue_text)),
        "角色统计": json.loads(audit_extract_role_stats(dialogue_text)),
        "问候收尾": json.loads(audit_check_greeting_closing(dialogue_text)),
    }
    return json.dumps(merged, ensure_ascii=False)

def _preflight_tool_pipeline(dialogue: str) -> Dict[str, Any]:
    return {
        "audit_count_dialogue_turns": json.loads(audit_count_dialogue_turns(dialogue)),
        "audit_scan_redline_lexicon": json.loads(audit_scan_redline_lexicon(dialogue)),
        "audit_extract_role_stats": json.loads(audit_extract_role_stats(dialogue)),
        "audit_check_greeting_closing": json.loads(audit_check_greeting_closing(dialogue)),
    }

def normalize_ticket_input(obj: Dict[str, Any]) -> Dict[str, Any]:
    """
    将工单 JSON（如 52150.json）转为审核 state 字段。
    对话正文优先使用非空的 messages，否则使用 comments。
    """
    messages = (obj.get("messages") or "").strip()
    comments = (obj.get("comments") or "").strip()
    raw_dialogue = messages if messages else comments
    dialogue = raw_dialogue
    lines = [line.strip() for line in raw_dialogue.splitlines() if line.strip()]
    prefixed_count = sum(bool(_ROLE_LINE.match(line)) for line in lines)
    role_source = "provided" if lines and prefixed_count == len(lines) else "unknown"
    if not messages and lines and prefixed_count == 0:
        dialogue = "\n".join(
            f"{'end-user' if index % 2 == 0 else 'agent'}: {line}"
            for index, line in enumerate(lines)
        )
        role_source = "inferred_alternation"
    raw_tag = (obj.get("tag") or "").strip()
    tag = raw_tag if raw_tag else "无额外标签"
    parent = (obj.get("parentTag") or "").strip()
    return {
        "dialogue": dialogue,
        "raw_dialogue": raw_dialogue,
        "role_source": role_source,
        "professional_tag": tag,
        "parent_tag": parent,
        "ticket_id": obj.get("ticketId"),
    }

def load_prompt_templates(prompt_file: str) -> Dict[str, str]:
    namespace: Dict[str, str] = {
        "context": "{context}",
        "tag": "{tag}",
        "tag_label": "{tag_label}",
        "knowledge": "{knowledge}",
    }
    with open(prompt_file, "r", encoding="utf-8") as f:
        prompt_code = f.read()
    if prompt_code.startswith("\ufeff"):
        prompt_code = prompt_code[1:]
    prompt_code = prompt_code.lstrip()
    exec(prompt_code, {}, namespace)
    out: Dict[str, str] = {
        "prompt_critical": namespace["prompt_critical"],
        "prompt_service": namespace["prompt_service"],
        "prompt_profeional": namespace["prompt_profeional"],
        "prompt_commucation": namespace["prompt_commucation"],
    }
    if "prompt_reflect" in namespace:
        out["prompt_reflect"] = namespace["prompt_reflect"]
    return out

def extract_json_object(text: str) -> Dict[str, Any]:
    if not text:
        return {}
    cleaned = text.strip().replace("```json", "").replace("```", "").strip()
    candidate = re.search(r"\{[\s\S]*\}", cleaned)
    if candidate:
        cleaned = candidate.group(0)
    try:
        return json.loads(cleaned)
    except Exception:
        try:
            return ast.literal_eval(cleaned)
        except Exception:
            return {}

def parse_score(score_text: str) -> int:
    match = re.search(r"(\d+)\s*/\s*(\d+)", score_text or "")
    if not match:
        return 0
    return int(match.group(1))

def _tool_trace_from_messages(messages: List[Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for m in messages:
        if isinstance(m, AIMessage) and getattr(m, "tool_calls", None):
            for tc in m.tool_calls:
                name = tc.get("name")
                out.append(
                    {
                        "tool_name": name,
                        "args": tc.get("args"),
                        "type": "tool_call",
                    }
                )
        if isinstance(m, ToolMessage):
            out.append(
                {
                    "tool_name": getattr(m, "name", None),
                    "result": m.content,
                    "type": "tool_result",
                }
            )
    return out

def _last_ai_text(messages: List[Any]) -> str:
    for m in reversed(messages):
        if isinstance(m, AIMessage) and m.content:
            return str(m.content)
    if messages:
        last = messages[-1]
        if hasattr(last, "content") and last.content:
            return str(last.content)
    return ""

def _run_react_agent(
    app: Any, user_prompt: str, *, state: "AuditState", branch: str
) -> Tuple[str, List[Dict[str, Any]]]:
    token = _professional_context.set((state.get("professional_tag", "无额外标签"), state.get("parent_tag", "")))
    try:
        out = app.invoke({"messages": [HumanMessage(content=user_prompt)]}, config={"recursion_limit": 16})
    finally:
        _professional_context.reset(token)
    msgs = list(out.get("messages", []))
    raw = _last_ai_text(msgs)
    trace = _tool_trace_from_messages(msgs)
    return raw, trace

def _inject_preflight(user_prompt: str, state: "AuditState") -> str:
    pre = state.get("tool_preflight")
    if not pre:
        return user_prompt
    block = json.dumps(pre, ensure_ascii=False, indent=2)
    return f"{user_prompt}\n\n【预检工具结果（已由系统执行，可直接引用）】\n{block}"

class AuditState(TypedDict, total=False):
    run_id: str
    branch_results: Dict[str, Any]
    dialogue: str
    raw_dialogue: str
    role_source: str
    professional_tag: str
    parent_tag: str
    professional_knowledge: str
    ticket_id: Any
    tool_preflight: Dict[str, Any]
    critical_raw: str
    critical_parsed: Dict[str, Any]
    critical_tool_calls: List[Dict[str, Any]]
    service_raw: str
    service_parsed: Dict[str, Any]
    service_tool_calls: List[Dict[str, Any]]
    professional_raw: str
    professional_parsed: Dict[str, Any]
    professional_tool_calls: List[Dict[str, Any]]
    communication_raw: str
    communication_parsed: Dict[str, Any]
    communication_tool_calls: List[Dict[str, Any]]
    reflection_raw: str
    reflection_parsed: Dict[str, Any]
    final_audit: Dict[str, Any]

def _apply_reflection_subagent_results(
    state: AuditState,
) -> Tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any], bool]:
    """
    若反思模块判定「需修订」且给出替换 dict，则覆盖对应子 Agent 解析结果。
    返回 (service_parsed, professional_parsed, communication_parsed, 是否应用修订)。
    """
    svc = state.get("service_parsed")
    prof = state.get("professional_parsed")
    comm = state.get("communication_parsed")
    svc_d: Dict[str, Any] = svc if isinstance(svc, dict) else {}
    prof_d: Dict[str, Any] = prof if isinstance(prof, dict) else {}
    comm_d: Dict[str, Any] = comm if isinstance(comm, dict) else {}
    ref = state.get("reflection_parsed")
    if not isinstance(ref, dict) or not valid_branch("reflection", ref):
        return svc_d, prof_d, comm_d, False
    if str(ref.get("反思结论", "")).strip() != "需修订":
        return svc_d, prof_d, comm_d, False
    revised = ref.get("修订后的子Agent结果")
    if not isinstance(revised, dict):
        return svc_d, prof_d, comm_d, False

    def pick(key: str, original: Dict[str, Any]) -> Dict[str, Any]:
        val = revised.get(key)
        if val is not None and isinstance(val, dict):
            return val
        return original

    return (
        pick("服务流程Agent", svc_d),
        pick("专业服务Agent", prof_d),
        pick("沟通规范Agent", comm_d),
        True,
    )

def _route_after_critical(state: AuditState) -> Literal["parallel_dims", "merge"]:
    parsed = state.get("critical_parsed") or {}
    if not isinstance(parsed, dict):
        return "merge"
    overall = parsed.get("总体结果")
    if not isinstance(overall, dict):
        return "merge"
    if str(overall.get("是否触犯", "")).strip() == "否":
        return "parallel_dims"
    return "merge"

def build_customer_audit_workflow(
    prompts: Dict[str, str],
    *,
    model_id: Optional[str] = None,
    professional_tag_default: str = "无额外标签",
    enable_reflection: bool = True,
    knowledge_registry_path: Optional[str] = None,
    model: Any = None,
    knowledge_access: Any = None,
):
    """
    构建 LangGraph 编译图（兼容旧函数名 build_customer_audit_workflow）。

    Returns:
        langgraph.graph.state.CompiledStateGraph
    """
    if knowledge_access is None:
        raise ValueError("请通过 AuditRuntime 构建审核流程，或显式传入 knowledge_access")
    settings = get_llm_settings(model_id)
    model = model or ChatOpenAI(
        model=settings.model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        temperature=0,
        timeout=settings.timeout_seconds,
        max_retries=0,
        extra_body={"response_format":{"type":"json_object"}},
        http_client=gateway_http_client(),
    )

    _knowledge_fetcher, _knowledge_source_meta = knowledge_access

    def audit_fetch_professional_knowledge(tag: str = "", parent_tag: str = "") -> str:
        """查询当前工单的专业规则。系统自动使用当前工单标签，参数可省略。"""
        context = _professional_context.get()
        if context is None:
            raise RuntimeError("知识工具必须在当前工单上下文中执行")
        tag, parent_tag = context
        result = _knowledge_fetcher(tag, parent_tag)
        return json.dumps(
            {"tag": tag, "parent_tag": parent_tag, "补充规则正文": result["rule_text"]},
            ensure_ascii=False,
        )

    tools_critical = [
        audit_merge_preflight_signals,
        audit_scan_redline_lexicon,
        audit_extract_role_stats,
        audit_count_dialogue_turns,
    ]
    tools_service = [
        audit_check_greeting_closing,
        audit_count_dialogue_turns,
        audit_extract_role_stats,
    ]
    tools_professional = [
        audit_fetch_professional_knowledge,
        audit_extract_role_stats,
        audit_count_dialogue_turns,
    ]
    tools_communication = [
        audit_scan_redline_lexicon,
        audit_check_greeting_closing,
        audit_count_dialogue_turns,
    ]

    agent_critical = create_agent(model, tools_critical)
    agent_service = create_agent(model, tools_service)
    agent_professional = create_agent(model, tools_professional)
    agent_communication = create_agent(model, tools_communication)

    _reflect_tmpl = prompts.get("prompt_reflect") or ""

    def node_preflight(state: AuditState) -> Dict[str, Any]:
        dialogue = (state.get("dialogue") or "").strip()
        return {
            "run_id": state.get("run_id") or uuid4().hex,
            "branch_results": {},
            "tool_preflight": _preflight_tool_pipeline(dialogue),
        }

    def node_critical(state: AuditState) -> Dict[str, Any]:
        dialogue = (state.get("dialogue") or "").strip()
        base = prompts["prompt_critical"].replace("{context}", dialogue)
        user_prompt = _inject_preflight(base, state) + _TOOL_USAGE_HINT
        def invoke():
            raw, trace = _run_react_agent(agent_critical, user_prompt, state=state, branch="critical")
            return raw, extract_json_object(raw), trace
        record = execute_branch(state, "critical", invoke)
        return {
            "critical_raw": record["raw"],
            "critical_parsed": record["result"] or {},
            "critical_tool_calls": record["tool_calls"],
            "branch_results": {"critical": record},
        }

    def _run_parallel_branch(
        name: str,
        app: Any,
        user_prompt: Any,
        state: AuditState,
    ) -> Tuple[str, Dict[str, Any]]:
        def invoke():
            prompt = user_prompt() if callable(user_prompt) else user_prompt
            raw, trace = _run_react_agent(app, prompt, state=state, branch=name)
            return raw, extract_json_object(raw), trace
        return name, execute_branch(state, name, invoke)

    def node_parallel_dims(state: AuditState) -> Dict[str, Any]:
        dialogue = (state.get("dialogue") or "").strip()
        tag = state.get("professional_tag") or professional_tag_default
        parent = (state.get("parent_tag") or "").strip()

        svc_base = prompts["prompt_service"].replace("{context}", dialogue)
        svc_prompt = _inject_preflight(svc_base, state) + _TOOL_USAGE_HINT

        professional_knowledge={}

        def prof_prompt():
            knowledge_result = _knowledge_fetcher(tag, parent)
            knowledge_text = knowledge_result["rule_text"]
            professional_knowledge['text']=knowledge_text
            prof_tpl = prompts["prompt_profeional"]
            prof_base = (prof_tpl.replace("{context}", dialogue)
                .replace("{tag_label}", tag).replace("{knowledge}", knowledge_text)
                .replace("{tag}", knowledge_text))
            return _inject_preflight(prof_base, state) + _TOOL_USAGE_HINT

        comm_base = prompts["prompt_commucation"].replace("{context}", dialogue)
        comm_prompt = _inject_preflight(comm_base, state) + _TOOL_USAGE_HINT

        results: Dict[str, Dict[str, Any]] = {}
        tasks = [
            ("service", agent_service, svc_prompt),
            ("professional", agent_professional, prof_prompt),
            ("communication", agent_communication, comm_prompt),
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futs = {
                pool.submit(_run_parallel_branch, n, a, p, state): n for n, a, p in tasks
            }
            for fut in as_completed(futs):
                key, record = fut.result()
                results[key] = record

        update = {"branch_results": {**state.get("branch_results", {}), **results}}
        update['professional_knowledge']=professional_knowledge.get('text','')
        for name, record in results.items():
            update[f"{name}_raw"] = record["raw"]
            update[f"{name}_parsed"] = record["result"] or {}
            update[f"{name}_tool_calls"] = record["tool_calls"]
        return update

    def node_reflect(state: AuditState) -> Dict[str, Any]:
        if any(state["branch_results"].get(name, {}).get("status") != "succeeded" for name in DIMENSIONS):
            return {"branch_results": {**state["branch_results"], "reflection": skipped("前置审核未完成")}}
        if not enable_reflection or not (_reflect_tmpl or "").strip():
            return {"reflection_raw": "", "reflection_parsed": {}}
        dialogue = (state.get("dialogue") or "").strip()
        pre = state.get("tool_preflight") or {}
        svc = state.get("service_parsed") or {}
        prof = state.get("professional_parsed") or {}
        comm = state.get("communication_parsed") or {}
        user_prompt = (
            _reflect_tmpl.replace("{context}", dialogue)
            .replace("{preflight}", json.dumps(pre, ensure_ascii=False))
            .replace("{service_result}", json.dumps(svc, ensure_ascii=False))
            .replace("{professional_result}", json.dumps(prof, ensure_ascii=False))
            .replace("{communication_result}", json.dumps(comm, ensure_ascii=False))
        )
        user_prompt += "\n\n## 必须遵循的原评分标准（对话另以上文为准）\n" + "\n\n".join(
            prompts[key].replace("{context}", "见上文对话").replace("{tag_label}", state.get("professional_tag", ""))
            .replace("{knowledge}", state.get('professional_knowledge','')).replace("{tag}", state.get('professional_knowledge',''))
            for key in ("prompt_service", "prompt_profeional", "prompt_commucation")
        )
        def invoke():
            resp = model.invoke([HumanMessage(content=user_prompt)])
            raw = str(resp.content)
            return raw, extract_json_object(raw), []
        record = execute_branch(state, "reflection", invoke)
        return {"reflection_raw": record["raw"], "reflection_parsed": record["result"] or {},
                "branch_results": {**state["branch_results"], "reflection": record}}

    def node_merge(state: AuditState) -> Dict[str, Any]:
        def _tool_trace() -> Dict[str, Any]:
            return {
                "预检工具聚合": state.get("tool_preflight"),
                "反思": {
                    "原始输出": state.get("reflection_raw"),
                    "解析结果": state.get("reflection_parsed"),
                },
                "模型工具调用摘要": {
                    "主控": state.get("critical_tool_calls") or [],
                    "服务流程": state.get("service_tool_calls") or [],
                    "专业服务": state.get("professional_tool_calls") or [],
                    "沟通规范": state.get("communication_tool_calls") or [],
                },
            }

        def _meta(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            base = {
                "run_id": state.get("run_id"),
                "ticketId": state.get("ticket_id"),
                "model_gateway": {"base_url": settings.base_url, "model": settings.model},
                "professional_tag": state.get("professional_tag"),
                "parent_tag": state.get("parent_tag"),
                "role_source": state.get("role_source"),
                "knowledge_source": {**_knowledge_source_meta, "actual_lookups": [
                    lookup for record in (state.get("branch_results") or {}).values() for lookup in record.get("knowledge_calls", [])
                ]},
            }
            if extra:
                base.update(extra)
            return base

        final = merge_execution(
            state, _meta(), _tool_trace(), _apply_reflection_subagent_results(state)
        )
        return {"final_audit": final}

    graph = StateGraph(AuditState)
    graph.add_node("preflight", node_preflight)
    graph.add_node("critical", node_critical)
    graph.add_node("parallel_dims", node_parallel_dims)
    use_reflect = bool(enable_reflection and (_reflect_tmpl or "").strip())
    if use_reflect:
        graph.add_node("reflect", node_reflect)
    graph.add_node("merge", node_merge)

    graph.add_edge(START, "preflight")
    graph.add_edge("preflight", "critical")
    graph.add_conditional_edges(
        "critical",
        _route_after_critical,
        {"parallel_dims": "parallel_dims", "merge": "merge"},
    )
    if use_reflect:
        graph.add_edge("parallel_dims", "reflect")
        graph.add_edge("reflect", "merge")
    else:
        graph.add_edge("parallel_dims", "merge")
    graph.add_edge("merge", END)

    return graph.compile()

def audit_dialogue(
    dialogue_text: str,
    *,
    prompt_file: Optional[str] = None,
    model_id: Optional[str] = None,
    professional_tag: str = "无额外标签",
    parent_tag: str = "",
    ticket_id: Optional[Any] = None,
    raw_dialogue: Optional[str] = None,
    role_source: str = "unknown",
    knowledge_registry_path: Optional[str] = None,
    enable_reflection: bool = True,
    session_state: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    from audit_runtime import AuditRuntime

    with AuditRuntime(prompt_file=prompt_file, model_id=model_id,
                      knowledge_registry_path=knowledge_registry_path,
                      enable_reflection=enable_reflection) as runtime:
        return runtime.audit_dialogue(
            dialogue_text, professional_tag=professional_tag, parent_tag=parent_tag,
            ticket_id=ticket_id, raw_dialogue=raw_dialogue, role_source=role_source,
            session_state=session_state, run_id=run_id,
        )

def audit_ticket(
    ticket: Dict[str, Any],
    *,
    prompt_file: Optional[str] = None,
    model_id: Optional[str] = None,
    knowledge_registry_path: Optional[str] = None,
    enable_reflection: bool = True,
    session_state: Optional[Dict[str, Any]] = None,
    run_id: Optional[str] = None,
) -> Dict[str, Any]:
    """使用工单 JSON（如 52150.json：ticketId / messages / comments / tag / parentTag）执行质检。"""
    norm = normalize_ticket_input(ticket)
    return audit_dialogue(
        norm["dialogue"],
        prompt_file=prompt_file,
        model_id=model_id,
        professional_tag=norm["professional_tag"],
        parent_tag=norm["parent_tag"],
        ticket_id=norm.get("ticket_id"),
        raw_dialogue=norm["raw_dialogue"],
        role_source=norm["role_source"],
        knowledge_registry_path=knowledge_registry_path,
        enable_reflection=enable_reflection,
        session_state=session_state,
        run_id=run_id,
    )

def build_mock_dialogues() -> List[Dict[str, str]]:
    return [
        {
            "id": "case_hit_redline",
            "dialogue": (
                "system: 正在连接客服\n"
                "end-user: 你好，我提现一直失败。\n"
                "agent: 别烦，我说了很多次了，你自己看公告。\n"
                "end-user: 你能帮我查一下吗？\n"
                "agent: 你再问我就把你拉黑。"
            ),
        },
        {
            "id": "case_pass_then_score",
            "dialogue": (
                "system: 正在连接客服\n"
                "end-user: 您好，我的订单一直显示处理中。\n"
                "agent: 您好，欢迎联系在线客服，我来协助您处理。\n"
                "end-user: 已经2小时了。\n"
                "agent: 请您提供订单号和下单时间，我先帮您排查；若仍异常我会为您升级工单给相关团队。\n"
                "end-user: 订单号是 A12345。\n"
                "agent: 已收到，我已提交团队处理，预计30分钟内同步结果。请问您还有其他问题吗？\n"
                "end-user: 没有了。\n"
                "agent: 感谢您的耐心，祝您生活愉快。"
            ),
        },
    ]


def save_audit_result(payload: Any, output_dir: Optional[Path] = None) -> Path:
    """Save a CLI audit result as UTF-8 JSON and return its file path."""
    directory = output_dir or Path(__file__).with_name("results")
    directory.mkdir(parents=True, exist_ok=True)
    filename = f"audit_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')}.json"
    target = directory / filename
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target

if __name__ == "__main__":
    import sys

    try:
        get_llm_settings()
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from exc

    if len(sys.argv) > 1:
        ticket_path = sys.argv[1]
        with open(ticket_path, "r", encoding="utf-8") as tf:
            ticket_data = json.load(tf)
        out = audit_ticket(ticket_data)
    else:
        demo_cases = build_mock_dialogues()
        results = []
        for case in demo_cases:
            results.append(
                {
                    "case_id": case["id"],
                    "audit_result": audit_dialogue(case["dialogue"]),
                }
            )
        out = results

    saved_path = save_audit_result(out)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"\n结果已保存到: {saved_path}")
