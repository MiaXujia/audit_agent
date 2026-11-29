"""A batch-owned model, compiled graph, knowledge snapshot and cache identity."""

from __future__ import annotations

import hashlib
from importlib.metadata import version
import json
from pathlib import Path
from typing import Any
from uuid import uuid4
from threading import Lock
import time

from langchain_openai import ChatOpenAI

from audit_execution import RESULT_VERSION
from audit_llm import create_gateway_http_client, get_llm_settings
from knowledge_client import KnowledgeProvider


ROOT = Path(__file__).resolve().parent


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class AuditRuntime:
    def __init__(self, *, prompt_file: str | None = None, model_id: str | None = None,
                 knowledge_registry_path: str | None = None, enable_reflection: bool = True):
        from audit_agent import build_customer_audit_workflow, load_prompt_templates

        self.settings = get_llm_settings(model_id)
        self.client = create_gateway_http_client()
        self.knowledge = None
        self._health_lock = Lock()
        self._gateway_healthy = True
        self._health_checked = time.monotonic()
        try:
            prompts = load_prompt_templates(prompt_file or str(ROOT / "prompt.txt"))
            self.knowledge = KnowledgeProvider(knowledge_registry_path)
            knowledge = (self.knowledge.lookup, self.knowledge.meta)
            response = self.client.get(
                self.settings.base_url.removesuffix("/v1") + "/model/info",
                headers={"Authorization": f"Bearer {self.settings.api_key}"}, timeout=5,
            )
            response.raise_for_status()
            deployments = []
            gateway_signatures = []
            for row in response.json().get("data", []):
                if row.get("model_name") == self.settings.model:
                    params = row.get("litellm_params") or {}
                    deployments.append({key: params.get(key) for key in (
                        "model", "api_base", "max_parallel_requests", "rpm", "tpm", "max_retries",
                    )})
                    gateway_signatures.append((row.get("model_info") or {}).get("audit_configuration_fingerprint"))
            if not deployments:
                raise ValueError(f"网关未提供模型别名 {self.settings.model}")
            self.cacheable = bool(all(gateway_signatures) and (self.knowledge.startup_error is None or self.knowledge.mode == "fallback"))
            self.manifest = {
                "result_version": RESULT_VERSION,
                "prompts": digest(prompts), "rules": self.knowledge.snapshot.version,
                "model": self.settings.model, "gateway": self.settings.base_url,
                "deployments": sorted(deployments, key=lambda row: json.dumps(row, sort_keys=True)),
                "effective_gateway_configurations": sorted(s for s in gateway_signatures if s),
                "client_timeout": self.settings.timeout_seconds,
                "output_mode": "json_object",
                "reflection": bool(enable_reflection and prompts.get("prompt_reflect")),
                "knowledge_source": {key: value for key, value in knowledge[1].items() if key != "server_pid"},
                "source": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                    "audit_agent.py", "audit_runtime.py", "audit_execution.py", "audit_llm.py", "knowledge_resolver.py", "knowledge_client.py", "mcp_knowledge_server.py", "env_config.py",
                )},
                "libraries": {name: version(name) for name in ("langchain", "langgraph", "langchain-openai", "mcp")},
                "local_gateway_references": {
                    "default_config": hashlib.sha256((ROOT / "gateway/config.yaml").read_bytes()).hexdigest(),
                    "dependencies": hashlib.sha256((ROOT / "gateway/requirements.lock.txt").read_bytes()).hexdigest(),
                },
            }
            self.configuration_fingerprint = digest(self.manifest)
            model = ChatOpenAI(
                model=self.settings.model, api_key=self.settings.api_key, base_url=self.settings.base_url,
                timeout=self.settings.timeout_seconds, max_retries=0, temperature=0, http_client=self.client,
                # Keep ordinary tool calls on SDK create(); parse() requires strict tools.
                extra_body={"response_format":{"type":"json_object"}},
            )
            self.app = build_customer_audit_workflow(
                prompts, model_id=model_id, enable_reflection=enable_reflection,
                knowledge_registry_path=self.knowledge.snapshot.path, model=model, knowledge_access=knowledge,
            )
        except Exception:
            self.close()
            raise

    def fingerprint(self, ticket: dict) -> str:
        return digest({"input": ticket, "configuration": self.configuration_fingerprint})

    def audit_ticket(self, ticket: dict, *, run_id: str | None = None) -> dict:
        from audit_agent import normalize_ticket_input

        norm = normalize_ticket_input(ticket)
        return self.audit_dialogue(
            norm["dialogue"], professional_tag=norm["professional_tag"], parent_tag=norm["parent_tag"],
            ticket_id=norm["ticket_id"], raw_dialogue=norm["raw_dialogue"], role_source=norm["role_source"], run_id=run_id,
        )

    def audit_dialogue(self, dialogue_text: str, *, professional_tag: str = "无额外标签", parent_tag: str = "",
                       ticket_id: Any = None, raw_dialogue: str | None = None, role_source: str = "unknown",
                       session_state: dict | None = None, run_id: str | None = None) -> dict:
        state = {
            "run_id": run_id or uuid4().hex, "dialogue": dialogue_text.strip(),
            "raw_dialogue": raw_dialogue if raw_dialogue is not None else dialogue_text,
            "role_source": role_source, "professional_tag": professional_tag,
            "parent_tag": parent_tag.strip(), "ticket_id": ticket_id,
        }
        result = self.app.invoke(state)
        if session_state is not None:
            session_state.clear()
            session_state.update(result)
        final = result["final_audit"]
        final["元数据"]["configuration_fingerprint"] = self.configuration_fingerprint
        return final

    def is_ready(self) -> bool:
        if self.client.is_closed or self.knowledge is None:
            return False
        provider=self.knowledge
        if provider.mode=='strict':
            connection=provider.client
            if provider.startup_error is not None or connection is None or connection.closed or connection.failure is not None or not connection.thread.is_alive():
                return False
        with self._health_lock:
            if time.monotonic()-self._health_checked > 2:
                try:
                    response=self.client.get(self.settings.base_url.removesuffix('/v1')+'/health/liveliness',timeout=1)
                    self._gateway_healthy=response.status_code==200
                except Exception:
                    self._gateway_healthy=False
                self._health_checked=time.monotonic()
        return self._gateway_healthy

    def close(self) -> None:
        try:
            if self.knowledge is not None:
                self.knowledge.close()
        finally:
            self.client.close()

    def __enter__(self) -> "AuditRuntime":
        return self

    def __exit__(self, *args) -> None:
        self.close()
