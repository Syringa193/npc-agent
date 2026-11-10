"""离线替身 provider：按简单规则生成合法 JSON 信封。

用途：不花钱、不需要 key 就能跑通管线和测试（mock 数据明确标注为 mock）。
接真实模型时换成 OpenAICompatProvider 即可，循环零改动。
"""

import json

from npc_agent.shared.messages import LLMRequest, LLMResponse


class MockProvider:
    async def complete(self, request: LLMRequest) -> LLMResponse:
        user_text = next(
            (m.content for m in reversed(request.messages) if m.role == "user"), ""
        )
        say, actions = self._reply(user_text)
        envelope = json.dumps({"say": say, "actions": actions}, ensure_ascii=False)
        return LLMResponse(text=envelope, model="mock")

    @staticmethod
    def _reply(text: str) -> tuple[str, list[dict]]:
        if "挥手" in text:
            return "哦，是在跟我打招呼吗？你好啊！", [{"type": "emote", "name": "wave"}]
        if any(g in text.lower() for g in ("你好", "您好", "hi", "hello")):
            return "你好啊，冒险者！今天想聊点什么？", [{"type": "emote", "name": "wave"}]
        if "?" in text or "？" in text:
            return "这事说来话长……嗯，我只知道村子里最近不太平。", [{"type": "emote", "name": "think"}]
        if any(w in text.lower() for w in ("再见", "拜拜", "bye")):
            return "路上小心，别再惹麻烦了。", [{"type": "emote", "name": "nod"}]
        return "嗯，我听着呢。石炉村的日子就是这样，慢慢你就习惯了。", []