"""Resolve local business rules for the professional audit agent.

The default tag.txt maps parent tags directly to rule text. An optional
structured registry may contain ``tags``, ``parent_tags`` and ``default``.
"""

from __future__ import annotations

import json
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, Optional, TypedDict

from env_config import load_env

load_env(keys={"AUDIT_KNOWLEDGE_REGISTRY"})


_NO_RULES = "未配置该业务标签的补充规则；请仅依据通用质检标准和对话原文评分。"


class KnowledgeLookupResult(TypedDict):
    matched: bool
    rule_text: str
    source: str
    registry_path: str
    rule_version: str
    match_level: str
    server_pid: NotRequired[int]
    fallback_reason: NotRequired[str]


def knowledge_registry_path_default(path: Optional[str] = None) -> str:
    """Choose an explicit registry path, environment override, or local default."""
    selected = path or os.getenv("AUDIT_KNOWLEDGE_REGISTRY")
    return str(Path(selected).expanduser()) if selected else str(
        Path(__file__).with_name("tag.txt")
    )


def resolve_professional_knowledge(
    tag: str,
    parent_tag: str = "",
    *,
    registry_path: Optional[str] = None,
) -> str:
    """Return an exact-tag rule, parent-tag rule, or a neutral fallback."""
    path = Path(knowledge_registry_path_default(registry_path))
    if not path.is_file():
        return _NO_RULES

    with path.open("r", encoding="utf-8-sig") as stream:
        registry = json.load(stream)
    return resolve_from_registry(registry, tag, parent_tag)


def resolve_from_registry(registry: dict, tag: str, parent_tag: str = "") -> str:
    """Resolve against a batch-owned immutable snapshot of the registry."""
    return lookup_registry(registry, tag, parent_tag)["rule_text"]


def lookup_registry(registry: dict, tag: str, parent_tag: str = "") -> dict:
    if not isinstance(registry, dict):
        raise ValueError("知识库 JSON 顶层必须是对象")
    candidates = []
    if "tags" not in registry and "parent_tags" not in registry:
        candidates.append(("parent_tag", registry.get(parent_tag.strip())))
    else:
        for section, key, level in (("tags", tag, "tag"), ("parent_tags", parent_tag, "parent_tag")):
            entries = registry.get(section, {})
            if not isinstance(entries, dict):
                raise ValueError(f"知识库字段 {section} 必须是对象")
            candidates.append((level, entries.get(key.strip())))
        candidates.append(("default", registry.get("default")))
    for level, value in candidates:
        if isinstance(value, str) and value.strip():
            return {"matched": True, "rule_text": value.strip(), "match_level": level}
    return {"matched": False, "rule_text": _NO_RULES, "match_level": "none"}


@dataclass(frozen=True)
class KnowledgeSnapshot:
    registry: dict
    path: str
    version: str

    @classmethod
    def load(cls, path: str | Path) -> "KnowledgeSnapshot":
        resolved = Path(path).resolve()
        raw = resolved.read_bytes()
        registry = json.loads(raw.decode("utf-8-sig"))
        if not isinstance(registry, dict):
            raise ValueError("知识库 JSON 顶层必须是对象")
        structured = "tags" in registry or "parent_tags" in registry
        sections = [registry.get(name, {}) for name in ("tags", "parent_tags")] if structured else [registry]
        if any(not isinstance(section, dict) or any(not isinstance(value, str) for value in section.values()) for section in sections):
            raise ValueError("知识库标签规则必须是字符串映射")
        if structured and "default" in registry and not isinstance(registry["default"], str):
            raise ValueError("默认规则必须是字符串")
        return cls(registry, str(resolved), hashlib.sha256(raw).hexdigest())

    def lookup(self, tag: str, parent_tag: str = "", *, source: str = "local") -> dict:
        if not isinstance(tag, str) or not isinstance(parent_tag, str):
            raise ValueError("tag 和 parent_tag 必须为字符串")
        return {**lookup_registry(self.registry, tag, parent_tag), "source": source,
                "registry_path": self.path, "rule_version": self.version}
