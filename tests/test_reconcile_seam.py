"""通用改边对账 seam：register_reconcile_policy + TargetsReconciled。"""

import tempfile
import unittest

from npc_agent.shared.inputs import UpdateEdge
from npc_agent.shared.turn import TargetsReconciled
from scenarios.harness import build


class ReconcileSeamTest(unittest.IsolatedAsyncioTestCase):
    async def test_custom_policy_invoked_and_targets_reconciled(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            api = h.pipeline.make_api()
            seen: list = []
            reconciled: list[TargetsReconciled] = []
            h.events.on_event(TargetsReconciled, lambda e: reconciled.append(e))

            def policy(event) -> list[str]:
                seen.append((event.source_id, event.target_id))
                return ["elder"]

            api.register_reconcile_policy(policy)
            await h.pipeline.submit(
                UpdateEdge("blacksmith", "elder", {"can_activate": True}, "test")
            )
            self.assertEqual(seen, [("blacksmith", "elder")])
            self.assertTrue(reconciled)
            self.assertIn("elder", reconciled[-1].target_ids)
            self.assertIn("test", reconciled[-1].reason)
            api.close()

    async def test_policy_undo_stops_invocation(self):
        with tempfile.TemporaryDirectory() as d:
            h = await build(save_dir=d)
            api = h.pipeline.make_api()
            calls: list = []
            api.register_reconcile_policy(lambda ev: calls.append(1) or [])
            await h.pipeline.submit(UpdateEdge("blacksmith", "elder", {}, "a"))
            self.assertEqual(len(calls), 1)
            api.close()
            await h.pipeline.submit(UpdateEdge("blacksmith", "elder", {}, "b"))
            self.assertEqual(len(calls), 1)  # 注销后不再调用


if __name__ == "__main__":
    unittest.main()