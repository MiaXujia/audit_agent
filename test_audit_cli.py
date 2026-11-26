import json
import tempfile
import unittest
import warnings
from pathlib import Path

import audit_agent


class AuditCliTests(unittest.TestCase):
    def test_saves_json_result_in_selected_directory(self):
        payload = [{"case_id": "demo", "audit_result": {"总分": "80/100"}}]
        with tempfile.TemporaryDirectory() as directory:
            target = audit_agent.save_audit_result(payload, Path(directory) / "results")
            self.assertEqual(target.parent, Path(directory) / "results")
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), payload)

    def test_workflow_build_has_no_deprecated_agent_warning(self):
        prompts = audit_agent.load_prompt_templates("prompt.txt")
        knowledge = (lambda tag, parent_tag="": {"rule_text": "test rules"}, {"mode": "test"})
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            workflow = audit_agent.build_customer_audit_workflow(prompts, knowledge_access=knowledge)
        self.assertIn("critical", workflow.get_graph().nodes)
        self.assertFalse(
            [w for w in caught if "create_react_agent" in str(w.message)]
        )


if __name__ == "__main__":
    unittest.main()
