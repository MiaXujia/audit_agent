"""Audit a JSON array of tickets, checkpointing each result and metrics."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

from batch_runner import run_batch, validate_audit_result
from audit_llm import get_llm_settings


ROOT = Path(__file__).parent


def main() -> None:
    parser = argparse.ArgumentParser(description="批量质检工单并逐条保存结果")
    parser.add_argument("--input", type=Path, default=ROOT / "test_data.json")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--limit", type=int, help="只处理前 N 条，便于冒烟测试")
    parser.add_argument("--max-inflight", type=int, help="同时执行的工单数，默认读取 AUDIT_MAX_INFLIGHT_TICKETS（2）")
    args = parser.parse_args()
    try:
        get_llm_settings()
    except RuntimeError as exc:
        parser.error(str(exc))
    tickets = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(tickets, list):
        parser.error("输入文件必须是工单 JSON 数组")
    if args.limit is not None:
        if args.limit < 1:
            parser.error("--limit 必须大于 0")
        tickets = tickets[:args.limit]
    output_dir = args.output_dir or ROOT / "results" / f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    print(f"结果目录: {output_dir}", flush=True)
    summary = run_batch(tickets, output_dir, max_inflight=args.max_inflight)
    print(json.dumps({key: value for key, value in summary.items() if key != "tickets"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
