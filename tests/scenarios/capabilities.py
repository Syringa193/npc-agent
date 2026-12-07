"""能力面场景：技能按需注入正文，proposal 在最终提交门落账。

全部走公开装配接口与记录流，不修改核心；技能正文只在 read_skill 后出现，
proposal 工具本身不写角色状态。
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from conversation.role.context.builder import ContextBuilder
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.types import LLMRequest, LLMResponse, RoleCard
from conversation.types import Activation
from examples.proposals import install_proposals
from examples.skills import install_skills
from pipeline import Pipeline
from tests.support.text_game import TextGame


class _CapabilityProvider:
    """先加载技能并提议修改，再返回最终台词。"""

    def __init__(self) -> None:
        """初始化脚本与请求快照。"""
        self.requests: list[LLMRequest] = []
        self._responses = [
            json.dumps(
                {
                    "say": None,
                    "actions": [],
                    "tools": [
                        {
                            "name": "read_skill",
                            "arguments": {"name": "negotiation"},
                            "call_id": "call:skill",
                        },
                        {
                            "name": "propose_role_update",
                            "arguments": {
                                "field": "configs",
                                "value": {"memory": {"note": "先听后说"}},
                            },
                            "call_id": "call:proposal",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            json.dumps(
                {"say": "我记住了。", "actions": []},
                ensure_ascii=False,
            ),
        ]

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回下一条脚本响应。"""
        self.requests.append(request)
        text = self._responses.pop(0)
        return LLMResponse(text=text, model="capability-scripted")


def _write_skill(root: Path) -> None:
    """写入一个只允许技能与提议工具的谈判技能。"""
    directory = root / "negotiation"
    directory.mkdir()
    (directory / "SKILL.md").write_text(
        "---\n"
        "name: negotiation\n"
        "description: 谈判技巧\n"
        "allowed-tools: [read_skill, propose_role_update]\n"
        "---\n"
        "先让对方说出底线，再做让步。\n",
        encoding="utf-8",
    )


async def run() -> dict:
    """运行技能加载与 proposal 提交的离线场景。"""
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        _write_skill(root)
        provider = _CapabilityProvider()
        pipeline = Pipeline(
            llm_provider=provider,
            context_builder=ContextBuilder(),
            record_store=MemoryRecordStore(),
            game_input=None,
            game_output=TextGame({"npc": "Npc"}),
        )
        skills = install_skills(
            pipeline,
            [root],
            roles={"npc": ["negotiation"]},
        )
        proposals = install_proposals(pipeline)
        try:
            await pipeline.open_role(
                RoleCard("npc", "Npc"),
                configs={
                    "tool": {
                        "allowed": ["read_skill", "propose_role_update"]
                    }
                },
            )
            result = await pipeline.perceive_role(
                "npc",
                {"text": "帮我谈判"},
                message_role="user",
                activation=Activation.FORCE,
            )
            view = pipeline.roles.view("npc")
        finally:
            proposals.close()
            skills.close()
            await pipeline.close()
        assert result is not None
        assert view is not None
        assert len(provider.requests) == 2
        first = "\n".join(
            message.content for message in provider.requests[0].messages
        )
        second = "\n".join(
            message.content for message in provider.requests[1].messages
        )
        assert "[技能说明：negotiation]" not in first
        assert "[技能说明：negotiation]" in second
        assert view.configs["memory"] == {"note": "先听后说"}
        return {
            "requests": len(provider.requests),
            "body_injected_after_read": True,
            "proposal_committed": view.configs["memory"],
            "active_after_turn": skills.runtime.active_names("npc"),
        }


if __name__ == "__main__":
    import asyncio

    print(json.dumps(asyncio.run(run()), ensure_ascii=False, indent=2))
