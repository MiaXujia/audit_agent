import json
import unittest
from pathlib import Path

from audit_agent import _preflight_tool_pipeline, _route_after_critical, normalize_ticket_input
from knowledge_resolver import knowledge_registry_path_default, resolve_professional_knowledge


ROOT = Path(__file__).parent


class TicketInputTests(unittest.TestCase):
    def test_plain_comments_are_labeled_by_alternating_speakers(self):
        ticket = json.loads((ROOT / "test_data.json").read_text(encoding="utf-8"))[0]
        normalized = normalize_ticket_input(ticket)
        lines = normalized["dialogue"].splitlines()
        self.assertEqual(len(lines), 10)
        self.assertTrue(lines[0].startswith("end-user: 你好，我的账户"))
        self.assertTrue(lines[1].startswith("agent: 您好，感谢您联系客服"))
        self.assertEqual(normalized["role_source"], "inferred_alternation")
        self.assertEqual(normalized["raw_dialogue"], ticket["comments"])
        preflight = _preflight_tool_pipeline(normalized["dialogue"])
        self.assertEqual(preflight["audit_count_dialogue_turns"]["按角色计数"], {"user": 5, "agent": 5})
        self.assertTrue(preflight["audit_check_greeting_closing"]["首条疑似问候"])

    def test_existing_role_prefixes_are_preserved(self):
        dialogue = "end-user: 你好\nagent: 您好"
        normalized = normalize_ticket_input({"messages": "", "comments": dialogue})
        self.assertEqual(normalized["dialogue"], dialogue)
        self.assertEqual(normalized["role_source"], "provided")

    def test_default_rules_cover_ticket_parent_tag(self):
        ticket = json.loads((ROOT / "test_data.json").read_text(encoding="utf-8"))[0]
        self.assertEqual(Path(knowledge_registry_path_default()).name, "tag.txt")
        knowledge = resolve_professional_knowledge(ticket["tag"], ticket["parentTag"])
        self.assertIn("用户反馈登录异常", knowledge)
        self.assertIn("扣10分", knowledge)

    def test_ambiguous_critical_decision_does_not_enter_scoring(self):
        state = {"critical_parsed": {"总体结果": {"是否触犯": "是/否"}}}
        self.assertEqual(_route_after_critical(state), "merge")


if __name__ == "__main__":
    unittest.main()
