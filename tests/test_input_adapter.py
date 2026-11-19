"""输入适配器契约：EngineEvent / BroadcastAdapter / group_resolver / 协议集成。"""

import tempfile
import unittest

from npc_agent.inbound import (
    BroadcastAdapter,
    EngineEvent,
    group_resolver,
)
from npc_agent.shared.inputs import EventKind, PerceivedEvent
from scenarios.harness import build


class BroadcastAdapterTest(unittest.TestCase):
    def test_fans_out_to_each_recipient(self):
        adapter = BroadcastAdapter(lambda ev: ["a", "b", "c"])
        event = EngineEvent(
            kind=EventKind.HEARD_SPEECH,
            source_id="player",
            text="大家好",
            salience=0.8,
        )
        perceived = adapter.adapt(event)
        self.assertEqual([p.role_id for p in perceived], ["a", "b", "c"])
        self.assertTrue(all(isinstance(p, PerceivedEvent) for p in perceived))
        self.assertTrue(all(p.kind == EventKind.HEARD_SPEECH for p in perceived))
        self.assertTrue(all(p.source_id == "player" for p in perceived))
        self.assertTrue(all(p.description == "大家好" for p in perceived))
        self.assertTrue(all(p.salience == 0.8 for p in perceived))

    def test_exclude_source_skips_originator(self):
        adapter = BroadcastAdapter(lambda ev: ["a", "b"], exclude_source=True)
        event = EngineEvent(kind=EventKind.HEARD_SPEECH, source_id="a", text="hi")
        self.assertEqual([p.role_id for p in adapter.adapt(event)], ["b"])

    def test_no_dedup_duplicate_recipients(self):
        adapter = BroadcastAdapter(lambda ev: ["a", "a", "b"])
        event = EngineEvent(kind=EventKind.WORLD_CHANGE, source_id="world")
        self.assertEqual([p.role_id for p in adapter.adapt(event)], ["a", "a", "b"])

    def test_empty_recipients_yields_nothing(self):
        adapter = BroadcastAdapter(lambda ev: [])
        event = EngineEvent(kind=EventKind.WORLD_CHANGE, source_id="world")
        self.assertEqual(adapter.adapt(event), [])


class GroupResolverTest(unittest.TestCase):
    def test_expands_group_to_sorted_members(self):
        resolve = group_resolver({"square": ["c", "a", "b"]})
        event = EngineEvent(kind=EventKind.HEARD_SPEECH, source_id="x", audience="square")
        self.assertEqual(resolve(event), ["a", "b", "c"])

    def test_unknown_audience_treated_as_single_role(self):
        resolve = group_resolver({"square": ["a"]})
        event = EngineEvent(kind=EventKind.HEARD_SPEECH, source_id="x", audience="solo")
        self.assertEqual(resolve(event), ["solo"])

    def test_empty_audience_uses_default(self):
        resolve = group_resolver({"square": ["a"]}, default=["a", "b"])
        event = EngineEvent(kind=EventKind.WORLD_CHANGE, source_id="world")
        self.assertEqual(resolve(event), ["a", "b"])

    def test_empty_audience_no_default_yields_nothing(self):
        resolve = group_resolver({"square": ["a"]})
        event = EngineEvent(kind=EventKind.WORLD_CHANGE, source_id="world")
        self.assertEqual(resolve(event), [])


class AdapterIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_broadcast_direct_address_opens_turns(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            ids = [r.id for r in h.roles.all()][:2]
            adapter = BroadcastAdapter(group_resolver({"all": ids}))
            event = EngineEvent(
                kind=EventKind.DIRECT_ADDRESS,
                source_id="player",
                text="你们好",
                audience="all",
            )
            perceived = adapter.adapt(event)
            self.assertEqual([p.role_id for p in perceived], ids)
            results = await h.pipeline.submit_batch(perceived)
            self.assertEqual(len(results), len(ids))
            self.assertTrue(all(r is not None for r in results))


if __name__ == "__main__":
    unittest.main()