"""静态拓扑：成员、边、通配展开；不持有节点状态或插件。"""

import unittest

from npc_agent.conversation.graph import Edge, EdgeSet, GraphTopology


class EdgeSetTest(unittest.TestCase):
    def test_add_remove_and_wildcard(self):
        edges = EdgeSet()
        edges.add_edge(Edge("a", "b"))
        self.assertIsNotNone(edges.edge("a", "b"))
        self.assertIsNone(edges.edge("a", "c"))
        edges.add_edge(Edge("a", "*"))
        self.assertIsNotNone(edges.edge("a", "c"))
        self.assertTrue(edges.remove_edge("a", "b"))
        self.assertFalse(edges.remove_edge("a", "b"))


class TopologyTest(unittest.TestCase):
    def test_members_and_edges_are_independent(self):
        topology = GraphTopology()
        topology.add_member("a")
        topology.add_member("b")
        topology.add_edge("a", "b")
        self.assertEqual(topology.members(), ("a", "b"))
        self.assertTrue(topology.has_member("a"))
        self.assertIsNotNone(topology.edge("a", "b"))
        topology.remove_member("b")
        self.assertFalse(topology.has_member("b"))

    def test_wildcard_expands_to_current_members(self):
        topology = GraphTopology()
        for role_id in ("a", "b", "c"):
            topology.add_member(role_id)
        topology.add_edge("a", "*")
        targets = {edge.target_id for edge in topology.out_edges("a")}
        self.assertEqual(targets, {"b", "c"})

    def test_snapshot_has_no_time_or_node_state(self):
        topology = GraphTopology()
        topology.add_member("a")
        snapshot = topology.snapshot()
        self.assertEqual(snapshot["members"], ["a"])
        self.assertNotIn("epoch", snapshot)
        self.assertNotIn("runtimes", snapshot)


if __name__ == "__main__":
    unittest.main()
