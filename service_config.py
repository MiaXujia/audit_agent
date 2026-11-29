"""Configuration for the single-process audit API."""

from dataclasses import dataclass, field
import os
from pathlib import Path

from env_config import load_env

ROOT = Path(__file__).resolve().parent


@dataclass(frozen=True)
class ServiceSettings:
    api_key: str = field(repr=False)
    database: Path = ROOT / "data/audit-jobs.sqlite3"
    workers: int = 2
    max_queued: int = 20
    queue_ttl: float = 600
    max_body_bytes: int = 262144
    caller_id: str = "default"

    def __post_init__(self):
        if len(self.api_key.strip()) < 16:
            raise ValueError("请设置至少 16 字符的独立 AUDIT_SERVICE_API_KEY")
        if min(self.workers, self.max_queued, self.queue_ttl, self.max_body_bytes) <= 0:
            raise ValueError("服务容量与超时配置必须大于 0")
        if self.workers > 2:
            raise ValueError("简单单体版本最多两个审核执行者")
        if not self.caller_id.strip() or len(self.caller_id) > 128:
            raise ValueError("AUDIT_SERVICE_CALLER_ID 需要为稳定的非空调用方标识")

    @classmethod
    def from_env(cls):
        load_env(
            keys={
                "AUDIT_SERVICE_API_KEY",
                "AUDIT_SERVICE_DATABASE",
                "AUDIT_SERVICE_WORKERS",
                "AUDIT_SERVICE_MAX_QUEUED",
                "AUDIT_SERVICE_QUEUE_TTL_SECONDS",
                "AUDIT_SERVICE_CALLER_ID",
            }
        )
        return cls(
            api_key=os.getenv("AUDIT_SERVICE_API_KEY", ""),
            database=Path(
                os.getenv(
                    "AUDIT_SERVICE_DATABASE", str(ROOT / "data/audit-jobs.sqlite3")
                )
            ).resolve(),
            workers=int(os.getenv("AUDIT_SERVICE_WORKERS", "2")),
            max_queued=int(os.getenv("AUDIT_SERVICE_MAX_QUEUED", "20")),
            queue_ttl=float(os.getenv("AUDIT_SERVICE_QUEUE_TTL_SECONDS", "600")),
            caller_id=os.getenv("AUDIT_SERVICE_CALLER_ID", "default"),
        )
