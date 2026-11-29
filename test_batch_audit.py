import json
import tempfile
import unittest
from pathlib import Path

from batch_audit import run_batch, validate_audit_result
from scripts.smoke_gateway import dimension_fixture


class BatchAuditTests(unittest.TestCase):
    def test_saves_each_ticket_and_summary_then_resumes(self):
        tickets = [{"ticketId": 1}, {"ticketId": 2}]
        calls = []

        def audit(ticket):
            calls.append(ticket["ticketId"])
            redline = ticket["ticketId"] == 1
            return {
                "主控Agent": {"总体结果": {"是否触犯": "是" if redline else "否"}},
                "子Agent结果": {} if redline else {
                    "服务流程Agent": dimension_fixture('service'),
                    "专业服务Agent": dimension_fixture('professional'),
                    "沟通规范Agent": {
                        '规范用语':{'得分':'5/25'},'接入时效':{'得分':'5/5'},
                        '沟通回复时效':{'得分':'5/5'},'转接规范':{'得分':'5/5'},
                        '总体结果':{'得分':'20/40'}},
                },
                "最终汇总": {"总分": "0/100" if redline else "80/100"},
            }

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            summary = run_batch(tickets, output, audit_fn=audit)
            self.assertEqual(calls, [1, 2])
            self.assertEqual(summary["completed"], 2)
            self.assertEqual(summary["redline_count"], 1)
            self.assertEqual(summary["average_score"], 40)
            self.assertEqual(json.loads((output / "ticket_1.json").read_text(encoding="utf-8"))["status"], "success")
            self.assertEqual(json.loads((output / "summary.json").read_text(encoding="utf-8"))["completed"], 2)

            run_batch(tickets, output, audit_fn=audit)
            self.assertEqual(calls, [1, 2])

    def test_rejects_missing_dimension_score(self):
        result = {
            "主控Agent": {"总体结果": {"是否触犯": "否"}},
            "子Agent结果": {
                "服务流程Agent": {"总体结果": {"得分": "20/20"}},
                "专业服务Agent": {},
                "沟通规范Agent": {"总体结果": {"得分": "40/40"}},
            },
            "最终汇总": {"总分": "60/100"},
        }
        self.assertFalse(validate_audit_result(result))


if __name__ == "__main__":
    unittest.main()
