"""inbound 适配器：开放载荷与显式激活意图。"""

import unittest

from inbound import (
    BroadcastAdapter,
    EngineEvent,
    direct_event,
    group_resolver,
)
from conversation.types import REACT, REPLY


class InputAdapterTest(unittest.TestCase):
    """适配器只处理投递，内容与插件语义保留在 payload。"""

    def test_direct_event_preserves_open_payload(self):
        """直接事件保留任意载荷，并显式使用 REPLY。"""
        payload = {"text": "你好", "custom": {"volume": 3}}
        event = direct_event("a", payload, source_id="player")
        self.assertEqual(event.role_id, "a")
        self.assertEqual(event.intent, REPLY)
        self.assertEqual(event.payload, payload)
        self.assertFalse(hasattr(event, "kind"))
        self.assertFalse(hasattr(event, "description"))

    def test_broadcast_expands_and_excludes_source(self):
        """广播按 resolver 展开；exclude_source 跳过发起者；载荷透传。"""
        adapter = BroadcastAdapter(
            group_resolver({"square": ["a", "b"]}), exclude_source=True
        )
        events = adapter.adapt(
            EngineEvent(
                source_id="b",
                payload={"text": "发生了一件事", "urgent": True},
                audience="square",
            )
        )
        self.assertEqual([event.role_id for event in events], ["a"])
        self.assertEqual(events[0].payload["urgent"], True)

    def test_broadcast_direct_address_is_explicit_reply(self):
        """广播对话由输入方显式指定 REPLY，不由 kind 推断。"""
        adapter = BroadcastAdapter(lambda event: ["a", "b"])
        events = adapter.adapt(
            EngineEvent(
                source_id="player",
                payload={"text": "大家好"},
                audience="village",
                intent=REPLY,
            )
        )
        self.assertEqual([event.intent for event in events], [REPLY, REPLY])

    def test_broadcast_ambient_event_stays_react(self):
        """普通广播事件保持 REACT，不把所有输入都当直接对话。"""
        adapter = BroadcastAdapter(lambda event: ["a"])
        event = adapter.adapt(
            EngineEvent(source_id="world", payload={"text": "变化"})
        )[0]
        self.assertEqual(event.intent, REACT)

    def test_group_resolver_falls_back_to_single_role(self):
        """audience 不是组时当作单个角色 id；为空用 default。"""
        resolver = group_resolver({"square": ["a", "b"]}, default=["c"])
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience="d")), ["d"]
        )
        self.assertEqual(
            resolver(EngineEvent(source_id="world", audience=None)), ["c"]
        )
