"""Studio 事实台账与记录域单元测试。"""

from __future__ import annotations

import json
import unittest

from pipeline import open_record_store
from studio.ledger import FactLedger
from studio.project import FactSpec
from studio.records import EVENT_WINDOW, StudioRecorder, SubmissionRecord


class FactLedgerTests(unittest.TestCase):
    """知识持有关系的初始、揭示与重放。"""

    def test_reveal_returns_only_new_holders(self) -> None:
        """揭示只返回新增持有者，重复揭示为空。"""
        ledger = FactLedger(
            {
                "f": FactSpec(
                    id="f",
                    text="事实",
                    known_by=("a",),
                    reveal_to=("b", "c"),
                )
            }
        )
        self.assertEqual(ledger.holders("f"), ("a",))
        self.assertEqual(ledger.reveal("f"), ("b", "c"))
        self.assertEqual(ledger.reveal("f"), ())
        self.assertEqual(ledger.holders("f"), ("a", "b", "c"))
        self.assertEqual(ledger.projection(), {"f": ["a", "b", "c"]})
        self.assertTrue(ledger.knows("c", "f"))

    def test_unknown_fact_reveal_fails_but_replay_is_ignored(self) -> None:
        """实时揭示未知事实报错；重放旧记录时静默跳过。"""
        ledger = FactLedger({})
        with self.assertRaisesRegex(ValueError, "事实不存在"):
            ledger.reveal("missing")
        ledger.apply("missing", ("a",))
        self.assertEqual(ledger.projection(), {})


class StudioRecorderTests(unittest.TestCase):
    """提交摘要与揭示记录的重放。"""

    def test_rebuild_restores_submissions_and_reveals(self) -> None:
        """重放同时恢复提交摘要并返回按序揭示。"""
        store = open_record_store("memory")
        recorder = StudioRecorder(store)
        recorder.reveal("f", ("a",))
        recorder.submission_started("s1", "all", "hello", 1.0)
        recorder.submission_completed(
            SubmissionRecord(
                id="s1",
                audience="all",
                text="hello",
                status="completed",
                result_count=1,
                event_count=3,
                output_count=2,
                created_at=1.0,
            )
        )
        reveals, changes = recorder.rebuild()
        self.assertEqual(reveals, (("f", ("a",)),))
        self.assertEqual(changes, ())
        self.assertEqual(len(recorder.submissions), 1)
        self.assertEqual(recorder.submissions[0].status, "completed")
        self.assertEqual(recorder.latest_seq(), 3)

    def test_rebuild_restores_change_records(self) -> None:
        """字段变化与提交、揭示一样可按记录重放。"""
        store = open_record_store("memory")
        recorder = StudioRecorder(store)
        recorder.change("r1", "card", {"data": {"mood": "calm"}}, True, "", 1.0)
        recorder.change(
            "r1", "configs.private", None, False, "write_policy", 2.0
        )
        reveals, changes = recorder.rebuild()
        self.assertEqual(reveals, ())
        self.assertEqual(len(changes), 2)
        self.assertEqual(recorder.change_total, 2)
        self.assertEqual(changes[0].field, "card")
        self.assertTrue(changes[0].accepted)
        self.assertFalse(changes[1].accepted)
        self.assertEqual(changes[1].reason, "write_policy")

    def test_events_keep_window_and_report_total(self) -> None:
        """事件投影只保留窗口大小，同时返回窗口前总数。"""
        store = open_record_store("memory")
        recorder = StudioRecorder(store)
        for index in range(EVENT_WINDOW + 5):
            store.append("dummy", {"index": index})
        events, total = recorder.events()
        self.assertEqual(total, EVENT_WINDOW + 5)
        self.assertEqual(len(events), EVENT_WINDOW)
        self.assertEqual(events[-1]["data"]["index"], EVENT_WINDOW + 4)

    def test_events_redact_secrets_across_the_window(self) -> None:
        """同一窗口中的秘密字段和后续引用都不会出现在事件投影。"""
        store = open_record_store("memory")
        store.append("role_snapshot", {"card": {"secrets": ["塔钥匙"]}})
        store.append(
            "model_request",
            {"messages": [{"content": "塔钥匙在钟楼"}]},
        )
        events, _ = StudioRecorder(store).events()
        serialized = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("塔钥匙", serialized)
        self.assertEqual(events[0]["data"]["card"]["secrets"], "[redacted]")

    def test_steps_use_committed_messages_and_self_observations(self) -> None:
        """步骤面板读取实际提交的台词与自身动作/效果观察。"""
        store = open_record_store("memory")
        store.append(
            "turn_started",
            {"role_id": "npc", "turn_id": "t1", "turn_seq": 1},
        )
        store.append(
            "step_prepared",
            {
                "role_id": "npc",
                "turn_id": "t1",
                "step": 0,
                "product": {
                    "commands": {
                        "say": "计划台词",
                        "actions": [{"type": "emote"}],
                        "effects": [{"kind": "move"}],
                    }
                },
                "metrics": {"model": "mock"},
            },
        )
        store.append(
            "msg_append",
            {
                "role_id": "npc",
                "entry": {
                    "kind": "speech",
                    "payload": {"text": "实际台词"},
                    "lane": "assistant",
                    "relation": "self",
                    "turn_id": "t1",
                    "step": 0,
                    "event_id": "t1:step:0:0:speech",
                },
            },
        )
        store.append(
            "msg_append",
            {
                "role_id": "npc",
                "entry": {
                    "kind": "action",
                    "payload": {"text": "挥手"},
                    "lane": "assistant",
                    "relation": "self",
                    "turn_id": "t1",
                    "step": 0,
                    "event_id": "t1:step:0:action:0",
                },
            },
        )
        store.append(
            "msg_append",
            {
                "role_id": "npc",
                "entry": {
                    "kind": "action",
                    "payload": {"text": "发送 move"},
                    "lane": "assistant",
                    "relation": "self",
                    "turn_id": "t1",
                    "step": 0,
                    "event_id": "t1:step:0:effect:0",
                },
            },
        )
        store.append(
            "role_patch_committed",
            {"role_id": "npc", "turn_id": "t1", "step": 0, "patch": {}},
        )
        store.append(
            "turn_usage",
            {"role_id": "npc", "turn_id": "t1", "step": 0},
        )
        store.append(
            "turn_completed", {"role_id": "npc", "turn_id": "t1"}
        )
        steps, total = StudioRecorder(store).steps()
        self.assertEqual(total, 1)
        step = steps[0]
        self.assertEqual(step["say"], "实际台词")
        self.assertTrue(step["spoke"])
        self.assertEqual(step["action_count"], 1)
        self.assertEqual(step["effect_count"], 1)

    def test_events_redact_secrets_learned_before_the_window(self) -> None:
        """窗口起点之前学到的秘密值仍会用于当前事件脱敏。"""
        store = open_record_store("memory")
        secret = store.append(
            "role_snapshot", {"card": {"secrets": ["塔钥匙"]}}
        )
        store.append(
            "model_response",
            {"response": {"text": "塔钥匙在钟楼"}},
        )
        events, total = StudioRecorder(store).events(after_seq=secret.seq)
        self.assertEqual(total, 1)
        serialized = json.dumps(events, ensure_ascii=False)
        self.assertNotIn("塔钥匙", serialized)
        self.assertIn("[redacted]", serialized)


if __name__ == "__main__":
    unittest.main()
