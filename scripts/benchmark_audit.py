"""Measure bounded audit batches against an already running gateway."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from audit_runtime import AuditRuntime
from batch_runner import run_batch


def main():
    parser = argparse.ArgumentParser(description="对指定开发工单测量并发表现，会产生模型 API 费用")
    parser.add_argument("--input", type=Path, required=True, help="开发工单 JSON 数组；没有默认测试集")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    if args.repeats < 1 or any(n < 1 for n in args.concurrency):
        parser.error("并发数和重复次数必须大于 0")
    tickets = json.loads(args.input.read_text(encoding="utf-8"))
    if not isinstance(tickets, list):
        parser.error("输入必须是工单数组")
    output = (args.output_dir or ROOT / "results/benchmarks") / uuid4().hex
    output.mkdir(parents=True)
    reports = []
    with AuditRuntime() as runtime:
        for repeat in range(1, args.repeats + 1):
            for trial, workers in enumerate(args.concurrency, 1):
                summary = run_batch(tickets, output / f"repeat-{repeat}-trial-{trial}-workers-{workers}",
                                    runtime=runtime, max_inflight=workers)
                reports.append({"repeat": repeat, "workers": workers,
                                "completed": summary["completed"], "errors": summary["errors"], **summary["performance"]})
    (output / "report.json").write_text(json.dumps(reports, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(reports, ensure_ascii=True, indent=2))
    print(f"Report: {output / 'report.json'}")


if __name__ == "__main__":
    main()
