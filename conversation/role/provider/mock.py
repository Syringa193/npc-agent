"""离线规则 provider：无需密钥即可生成对话与只读工具信封。

规则只服务测试和演示，不代表真实模型能力。固定剧情场景应自备 ScriptedProvider；
看到文本工具结果后 MockProvider 返回最终台词。
"""

import json

from conversation.role.types import LLMRequest, LLMResponse

_TOOL_HINTS = ("看看", "查看", "周围", "观察", "look")
_TIME_HINTS = ("几点", "时间", "time")


class MockProvider:
    """离线规则型 provider，用于测试与无密钥演示。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按消息内容生成合法 JSON 响应。"""
        messages = request.messages
        tool_results = [
            m.content for m in messages if m.content.startswith("[工具结果")
        ]
        if tool_results:
            return self._after_tool(tool_results[-1])

        last = messages[-1] if messages else None
        last_user = last.content if last is not None and last.role == "user" else ""
        if last_user:
            if any(k in last_user.lower() for k in _TOOL_HINTS):
                return self._tool_call("look")
            if any(k in last_user.lower() for k in _TIME_HINTS):
                return self._tool_call("get_time")

        if last is not None and last.role == "system" and "[本轮触发]" in last.content:
            say, actions = self._react(last.content)
        else:
            reply_text = last_user or next(
                (m.content for m in reversed(messages) if m.role == "user"), ""
            )
            say, actions = self._reply(reply_text)
        envelope = json.dumps(
            {"version": 1, "say": say, "actions": actions}, ensure_ascii=False
        )
        return LLMResponse(text=envelope, model="mock")

    @staticmethod
    def _tool_call(name: str) -> LLMResponse:
        """生成一个工具调用信封。"""
        envelope = json.dumps(
            {
                "version": 1,
                "say": None,
                "actions": [],
                "tools": [{"name": name, "arguments": {}}],
            },
            ensure_ascii=False,
        )
        return LLMResponse(text=envelope, model="mock")

    @staticmethod
    def _after_tool(text: str) -> LLMResponse:
        """根据工具结果生成最终回复。"""
        say = "（打量四周）我看了看，没什么异常。"
        try:
            payload = json.loads(text.split("\n", 1)[1])
            view = payload.get("view") if isinstance(payload, dict) else None
            if isinstance(view, dict):
                say = (
                    f"（打量四周）我在{view.get('my_location') or '原地'}，"
                    f"现在是{view.get('time_of_day') or '白天'}。"
                )
            elif isinstance(payload, dict) and "time_of_day" in payload:
                say = f"（抬头看天）现在是{payload.get('time_of_day')}，第{payload.get('day')}天。"
        except (ValueError, IndexError, AttributeError):
            pass
        return LLMResponse(
            text=json.dumps(
                {"version": 1, "say": say, "actions": []}, ensure_ascii=False
            ),
            model="mock",
        )

    @staticmethod
    def _react(text: str) -> tuple[str | None, list[dict]]:
        """根据环境事件决定回应或沉默。"""
        if any(k in text for k in ("偷", "贼", "救命", "打架", "喊")):
            return "什么？出什么事了？", [{"type": "emote", "name": "alert"}]
        # 不感兴趣：沉默，但仍做一个观察动作，顺便演示 say=null 的合法路径
        return None, [{"type": "emote", "name": "look"}]

    @staticmethod
    def _reply(text: str) -> tuple[str, list[dict]]:
        """根据玩家输入生成简单回复与动作。"""
        if "挥手" in text:
            return "哦，是在跟我打招呼吗？你好啊！", [{"type": "emote", "name": "wave"}]
        if any(g in text.lower() for g in ("你好", "您好", "hi", "hello")):
            return "你好啊，冒险者！今天想聊点什么？", [{"type": "emote", "name": "wave"}]
        if "?" in text or "？" in text:
            return "这事说来话长……嗯，我只知道最近不太平。", [{"type": "emote", "name": "think"}]
        if any(w in text.lower() for w in ("再见", "拜拜", "bye")):
            return "路上小心，别再惹麻烦了。", [{"type": "emote", "name": "nod"}]
        return "嗯，我听着呢，慢慢你就习惯了。", []
