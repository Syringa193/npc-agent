"""基础角色状态：激活状态、信箱；角色回合态由 TurnState 独立验证。"""

import unittest

from npc_agent.conversation.graph.messages import SpeechMessage
from npc_agent.conversation.runtime.role_state import RoleState, ActivationState
from npc_agent.conversation.runtime.turn_state import TurnState
from npc_agent.shared.turn import TurnAbortedError, TurnPhase, TurnToken


def _token(activation=0):
    return TurnToken("x:1", "x", 1, activation)


class RoleStateTest(unittest.TestCase):
    def test_activate_idle_to_queued(self):
        state = RoleState("x")
        self.assertIs(state.state, ActivationState.IDLE)
        self.assertTrue(state.activate())
        self.assertIs(state.state, ActivationState.QUEUED)
        self.assertFalse(state.activate())

    def test_plain_message_only_inbox(self):
        state = RoleState("x")
        state.receive(SpeechMessage(source_id="a", text="普通信息"))
        self.assertIs(state.state, ActivationState.IDLE)
        self.assertEqual(len(state.inbox), 1)

    def test_activating_message_queues(self):
        state = RoleState("x")
        state.receive(
            SpeechMessage(source_id="a", text="回应"), activate=True
        )
        self.assertIs(state.state, ActivationState.QUEUED)
        self.assertTrue(state.inbox_has_activation)

    def test_dropped_message_not_kept(self):
        state = RoleState("x")
        state.receive(
            SpeechMessage(source_id="a", text="丢"), keep=False
        )
        self.assertEqual(state.inbox, [])
        self.assertIs(state.state, ActivationState.IDLE)

    def test_take_inbox_clears(self):
        state = RoleState("x")
        state.receive(SpeechMessage(source_id="a", text="一"))
        state.receive(SpeechMessage(source_id="a", text="二"))
        taken = state.take_inbox()
        self.assertEqual(len(taken), 2)
        self.assertFalse(state.inbox)


class TurnStateTest(unittest.TestCase):
    def test_interrupt_idle_noop(self):
        self.assertFalse(TurnState().interrupt())

    def test_interrupt_running_requests_abort(self):
        state = TurnState()
        state.current_token = _token()
        self.assertTrue(state.interrupt("cut"))
        self.assertTrue(state.abort_requested)

    def test_cancel_respects_commit_point(self):
        class _Task:
            def done(self):
                return False

            def cancel(self):
                raise AssertionError("提交点之后不应取消")

        state = TurnState()
        state.phase = TurnPhase.DISPATCHING
        state.current_task = _Task()
        self.assertFalse(state.cancel_current_task())

    def test_token_activation_invalid_raises(self):
        state = TurnState()
        state.bump_activation()
        with self.assertRaises(TurnAbortedError):
            state.raise_if_token_invalid(_token(activation=0))


if __name__ == "__main__":
    unittest.main()
