"""Read local gateway attempt observations; absence is reported as unknown."""

from __future__ import annotations

import json
import os
from pathlib import Path


def gateway_observations(run_id: str) -> dict:
    path = Path(os.getenv("AUDIT_GATEWAY_LOG", str(Path(__file__).parent / "gateway/logs/requests.jsonl")))
    counts = {"deployment_attempt": 0, "deployment_failed": 0, "received": 0}
    if path.is_file():
        with path.open(encoding="utf-8") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get("run_id") == run_id and event.get("event") in counts:
                    counts[event["event"]] += 1
    return {
        "upstream_attempt_count": counts["deployment_attempt"] or None,
        "deployment_failure_count": counts["deployment_failed"] if counts["received"] else None,
        "attempt_observation_scope": "local_gateway_deployment_hook" if counts["deployment_attempt"] else "unavailable",
    }
