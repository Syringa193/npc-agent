"""RoleAgent 测试：模型提供、工具循环、结果路由与角色钩子。"""


import asyncio
import json
import tempfile
import unittest
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from conversation.actions import ActionRegistry, DataclassActionCodec, default_action_registry
from conversation.tool_registry import ToolRegistry
from conversation.role import Role, RoleCard, RoleServices
from conversation.role.agent.agent_loop import run_agent_loop
from conversation.role.agent.response_parse import DefaultResponseParse
from conversation.role.agent.role_agent import RoleAgent
from conversation.role.agent.tool_limits import install_tool_limits, truncate_tool_text
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.compaction import CompactionReport, CompactionResult
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.provider.mock import MockProvider
from conversation.role.provider.openai_compat import OpenAICompatProvider
from conversation.role.provider.retry import RetryingProvider, is_retryable
from conversation.role.provider.model_routing import RoutingProvider
from conversation.role.types import (
    ContextBlock,
    ContextBuild,
    HistoryEntry,
    LLMRequest,
    LLMResponse,
    LLMResponseReceived,
    Message,
    ModelResponse,
    ResponseParseError,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    RuntimeCommands,
    StabilityTier,
    ToolCall,
    ToolCompleted,
    ToolExchange,
    ToolInvoked,
    ToolResult,
    TurnPhase,
    TurnToken,
    TurnProduct,
)
from conversation.turn_events import HistoryCommitted, TurnAborted
from conversation.effects import EffectRegistry, default_effect_registry
from conversation.event_stream import EventStream
from conversation.types import EffectResult
from tests.support.assets import load_role_cards
from tests.support.harness import build as build_scenario


class ToolArgumentValidationTest(unittest.IsolatedAsyncioTestCase):
    """工具执行前按注册 schema 拒绝非法参数。"""

    async def test_invalid_arguments_do_not_call_handler(self):
        """缺少必填字段时返回错误结果且不执行 handler。"""
        calls = []

        async def handler(call, role_id):
            """记录合法调用。"""
            calls.append(call)
            return ToolResult(call.call_id, True, {"ok": True})

        registry = ToolRegistry()
        registry.register(
            "look",
            handler,
            schema={
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
                "additionalProperties": False,
            },
        )
        missing = await registry.execute(ToolCall("1", "look", {}), "npc")
        wrong_type = await registry.execute(
            ToolCall("2", "look", {"target": 3}), "npc"
        )
        valid = await registry.execute(
            ToolCall("3", "look", {"target": "gate"}), "npc"
        )
        self.assertFalse(missing.ok)
        self.assertIn("invalid_arguments", missing.error)
        self.assertFalse(wrong_type.ok)
        self.assertTrue(valid.ok)
        self.assertEqual([call.call_id for call in calls], ["3"])

    def test_falsey_non_object_tool_arguments_are_rejected(self):
        """只有 None 或缺失参数按空对象处理，其他 falsey 值必须拒绝。"""
        parser = DefaultResponseParse()
        for value in ([], "", 0, False):
            with self.subTest(value=value):
                with self.assertRaises(ResponseParseError):
                    parser.parse(
                        json.dumps(
                            {"tools": [{"name": "look", "arguments": value}]}
                        )
                    )


class ToolOutputLimitTest(unittest.IsolatedAsyncioTestCase):
    """工具文本同时受字节与行数约束。"""

    def test_truncation_respects_utf8_and_retain_side(self):
        """中文按 UTF-8 字节裁剪，头尾选择符合配置。"""
        text = "第一行\n第二行\n第三行"
        head, changed = truncate_tool_text(
            text, max_bytes=100, max_lines=2, retain="head"
        )
        tail, _ = truncate_tool_text(
            text, max_bytes=100, max_lines=2, retain="tail"
        )
        self.assertTrue(changed)
        self.assertIn("第一行", head)
        self.assertNotIn("第三行", head)
        self.assertIn("第三行", tail)
        self.assertNotIn("第一行", tail)
        self.assertIn("截断", head)

    async def test_default_hook_limits_successful_results_only(self):
        """默认钩子裁剪成功结果，不改变失败结果。"""
        hooks = RoleHooks()
        api = RoleHookAPI(hooks, builder=ContextBuilder())
        install_tool_limits(api, max_bytes=100, max_lines=1, retain="tail")
        context = RoleHookContext(TurnToken("t", "npc", 1, 0), "react")
        call = ToolCall("1", "logs", {})
        limited = await hooks.after_tool_call(
            context,
            ToolExchange("npc", call, ToolResult("1", True, "旧\n新")),
        )
        failed = await hooks.after_tool_call(
            context,
            ToolExchange("npc", call, ToolResult("1", False, error="no")),
        )
        self.assertEqual(limited.result.content, "...[截断：原 7 字节/2 行，保留尾部]")
        self.assertLessEqual(len(limited.result.content.encode("utf-8")), 100)
        self.assertLessEqual(len(limited.result.content.splitlines()), 1)
        self.assertEqual(failed.result.error, "no")
        api.close()


class _ToolThenSpeechProvider:
    """首轮请求工具，次轮返回台词的 provider。"""

    def __init__(self) -> None:
        """保存模型请求。"""
        self.requests = []

    async def complete(self, request):
        """按请求次数返回工具调用或最终台词。"""
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", "look", {})],
            )
        return LLMResponse(text='{"say": "done", "actions": []}')


class _TurnHost:
    """RoleAgent 的最小宿主替身。"""

    def __init__(self, token):
        """保存当前令牌。"""
        self.current_token = token

    def advance_phase(self, phase):
        """忽略测试相位变化。"""
        return None

    def raise_if_aborted(self):
        """测试不中止。"""
        return None

    def raise_if_token_invalid(self, token):
        """测试不淘汰令牌。"""
        return None


class AgentEventIsolationTest(unittest.IsolatedAsyncioTestCase):
    """观测事件使用独立快照，订阅者不能改写执行数据。"""

    async def test_llm_and_tool_events_are_snapshots(self):
        """修改模型文本、工具参数或结果不会影响解析与后续请求。"""
        requests = []
        tool_calls = []

        class Provider:
            """先返回文本工具信封，再返回最终台词。"""

            async def complete(self, request):
                """记录请求并返回预置响应。"""
                requests.append(request)
                if len(requests) == 1:
                    return LLMResponse(
                        text=json.dumps(
                            {
                                "say": None,
                                "actions": [],
                                "tools": [
                                    {"name": "look", "arguments": {"target": "原值"}}
                                ],
                            },
                            ensure_ascii=False,
                        )
                    )
                return LLMResponse(text='{"say":"完成","actions":[]}')

        async def look(call):
            """记录工具实际收到的参数。"""
            tool_calls.append(call)
            return ToolResult(call.call_id, True, {"value": "原结果"})

        events = EventStream()

        def mutate_llm(event):
            """尝试改写模型响应文本。"""
            event.response.text = '{"say":"被篡改","actions":[]}'

        def mutate_tool_call(event):
            """尝试改写工具参数。"""
            event.call.arguments["target"] = "被篡改"

        def mutate_tool_result(event):
            """尝试改写工具结果。"""
            event.result.content["value"] = "被篡改"

        events.on_event(LLMResponseReceived, mutate_llm)
        events.on_event(ToolInvoked, mutate_tool_call)
        events.on_event(ToolCompleted, mutate_tool_result)
        token = TurnToken("npc:1", "npc", 1, 0)
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            Provider(),
            RoleHooks(),
            events,
            Role(RoleCard("npc")),
            _TurnHost(token),
            hook_context=RoleHookContext(token, "reply"),
            response_parse=DefaultResponseParse(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(result.response.say, "完成")
        self.assertEqual(tool_calls[0].arguments, {"target": "原值"})
        self.assertIn("原结果", requests[1].messages[-1].content)
        self.assertNotIn("被篡改", requests[1].messages[-1].content)

    async def test_fallback_preserves_usage_from_previous_tool_round(self):
        """后续模型失败降级时保留前一轮已获得的 provider 用量。"""
        calls = 0

        class Provider:
            """首轮返回工具调用，次轮抛出异常。"""

            async def complete(self, request):
                """模拟工具轮后的模型失败。"""
                nonlocal calls
                calls += 1
                if calls == 1:
                    return LLMResponse(
                        text=json.dumps(
                            {
                                "say": None,
                                "actions": [],
                                "tools": [{"name": "look", "arguments": {}}],
                            }
                        ),
                        usage={"total_tokens": 7},
                    )
                raise RuntimeError("boom")

        async def look(call):
            """返回空观察。"""
            return ToolResult(call.call_id, True, {})

        token = TurnToken("npc:1", "npc", 1, 0)
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            Provider(),
            RoleHooks(),
            EventStream(),
            Role(RoleCard("npc")),
            _TurnHost(token),
            hook_context=RoleHookContext(token, "reply"),
            response_parse=DefaultResponseParse(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(result.usage, {"total_tokens": 7})
        self.assertEqual(result.response.say, "……")


class ToolLoopDecisionTest(unittest.IsolatedAsyncioTestCase):
    """插件可在工具回填后结束循环，避免无意义追加请求。"""

    async def test_finish_after_tool_batch_skips_next_request_and_routes_model(self):
        """继续闸门拒绝后保留响应、清空工具调用并应用模型路由。"""
        async def look(call, role_id):
            """返回只读观察。"""
            return ToolResult(call.call_id, True, {"target": "gate"})

        tools = ToolRegistry()
        tools.register("look", look)
        provider = _ToolThenSpeechProvider()
        hooks = RoleHooks()
        decisions = []

        def stop(context, state):
            """记录本批工具并结束循环。"""
            decisions.append(state)
            return False

        hooks.on_tool_loop_continue(stop)

        def route_request(context, request):
            """为每次模型请求设置显式路由与输出上限。"""
            return replace(request, model="cheap", max_tokens=64)

        hooks.on_before_llm_request(route_request)
        role = Role(RoleCard("npc", tool_config={"allowed": ["look"]}))
        role.attach_services(
            RoleServices(
                context=ContextBuilder(),
                provider=provider,
                store=Mock(),
                hooks=hooks,
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
                tool_gateway=tools,
                tool_schema_provider=tools,
            )
        )
        token = TurnToken("npc:1", "npc", 1, 0)
        outcome = await RoleAgent(
            context_builder=ContextBuilder(),
            llm_provider=provider,
            role_hooks=hooks,
            events=EventStream(),
            game_view_provider=lambda role_id: {},
            tool_gateway=tools,
            tool_schema_provider=tools,
        ).run(role, "react", {"text": "看"}, token, _TurnHost(token))
        self.assertIsNone(outcome.model_response.say)
        self.assertEqual(outcome.model_response.tool_calls, [])
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(provider.requests[0].model, "cheap")
        self.assertEqual(provider.requests[0].max_tokens, 64)
        self.assertEqual(len(decisions), 1)
        self.assertEqual(decisions[0].exchanges[0].result.content, {"target": "gate"})

    async def test_llm_request_open_data_survives_tool_rounds(self):
        """自定义请求 data 在工具循环的后续请求中保留。"""
        async def look(call, role_id):
            """返回只读观察。"""
            return ToolResult(call.call_id, True, {})

        tools = ToolRegistry()
        tools.register("look", look)
        provider = _ToolProvider("look")
        hooks = RoleHooks()
        calls = 0

        def set_once(context, request):
            """只在首轮写入扩展数据。"""
            nonlocal calls
            if calls == 0:
                request.data["trace"] = "x"
            calls += 1
            return request

        hooks.on_before_llm_request(set_once)
        role = Role(RoleCard("npc", tool_config={"allowed": ["look"]}))
        role.attach_services(
            RoleServices(
                context=ContextBuilder(),
                provider=provider,
                store=Mock(),
                hooks=hooks,
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
                tool_gateway=tools,
                tool_schema_provider=tools,
            )
        )
        token = TurnToken("npc:1", "npc", 1, 0)
        await role.run_turn("react", {"text": "看"}, token, _RoleContractTurnHost(token))
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(provider.requests[0].data, {"trace": "x"})
        self.assertEqual(provider.requests[1].data, {"trace": "x"})


class RoleHookContextTest(unittest.IsolatedAsyncioTestCase):
    """角色钩子收到显式回合身份。"""

    async def test_hook_context_identifies_role_and_turn(self):
        """全局钩子可区分并发角色与回合。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(save_dir=directory)
            seen = []

            def capture(context, build):
                """记录上下文并保持原组装结果。"""
                seen.append(context)
                return None

            h.stack.role_api.on_after_context_build(capture)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "你好"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNotNone(result)
            context = seen[-1]
            self.assertEqual(context.role_id, "blacksmith")
            self.assertEqual(context.turn_id, result.turn_id)
            self.assertEqual(context.intent_kind, "reply")

    async def test_all_role_hooks_run_through_public_pipeline(self):
        """LLM、parse 与 tool 钩子通过公共 Pipeline 路径端到端执行。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                _ToolProvider("look"), save_dir=directory
            )
            seen = []
            contexts = []

            def capture(name):
                """生成记录钩子调用的回调。"""
                def callback(context, payload):
                    """记录钩子与回合身份并保持原载荷。"""
                    seen.append(name)
                    contexts.append(context)
                    return payload
                return callback

            def allow_tool(context, call_context):
                """放行工具并记录调用。"""
                seen.append("before_tool")
                contexts.append(context)
                return True

            def rewrite_response(context, response):
                """改写最终台词并记录钩子。"""
                seen.append("after_parse")
                contexts.append(context)
                return ModelResponse(
                    say="hooked",
                    actions=response.actions,
                    effects=response.effects,
                    tool_calls=response.tool_calls,
                    data=response.data,
                )

            h.stack.role_api.on_before_llm_request(capture("before_llm"))
            h.stack.role_api.on_before_parse(capture("before_parse"))
            h.stack.role_api.on_after_parse(rewrite_response)
            h.stack.role_api.on_before_tool_call(allow_tool)
            h.stack.role_api.on_after_tool_call(capture("after_tool"))
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "看看"},
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "hooked")
            self.assertIn("before_llm", seen)
            self.assertIn("before_parse", seen)
            self.assertIn("after_parse", seen)
            self.assertIn("before_tool", seen)
            self.assertIn("after_tool", seen)
            self.assertTrue(
                all(context.role_id == "blacksmith" for context in contexts)
            )
            self.assertTrue(
                all(context.turn_id == result.turn_id for context in contexts)
            )

    async def test_async_role_hooks_are_awaited(self):
        """异步请求变换、响应变换与工具闸门都必须真实执行。"""
        with tempfile.TemporaryDirectory() as directory:
            provider = _ToolProvider("look")
            h = await build_scenario(provider, save_dir=directory)
            seen = []

            async def route_request(context, request):
                """异步设置模型路由并记录调用。"""
                seen.append("before_llm")
                return replace(request, model="cheap")

            async def rewrite_response(context, response):
                """异步改写最终台词并保留工具轮次。"""
                if response.tool_calls:
                    return None
                seen.append("after_parse")
                return ModelResponse(say="async hooked")

            async def allow_tool(context, call_context):
                """异步放行工具调用。"""
                seen.append("before_tool")
                return True

            h.stack.role_api.on_before_llm_request(route_request)
            h.stack.role_api.on_after_parse(rewrite_response)
            h.stack.role_api.on_before_tool_call(allow_tool)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "看看"},
                intent="reply",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "async hooked")
            self.assertEqual(
                seen,
                ["before_llm", "before_tool", "before_llm", "after_parse"],
            )
            self.assertTrue(
                all(request.model == "cheap" for request in provider.requests)
            )


class _ToolProvider:
    """先请求工具，再返回最终台词的 provider。"""

    def __init__(self, tool_name: str = "ping") -> None:
        """保存两次模型请求与首轮工具名。"""
        self.requests: list[LLMRequest] = []
        self.tool_name = tool_name

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """第一轮返回原生工具调用，第二轮返回台词。"""
        self.requests.append(request)
        if len(self.requests) == 1:
            return LLMResponse(
                text="",
                tool_calls=[ToolCall("call:1", self.tool_name, {})],
            )
        return LLMResponse(text='{"say": "done", "actions": []}')


class _RoleContractTurnHost:
    """RoleAgent 需要的最小回合宿主。"""

    def __init__(self, token: TurnToken) -> None:
        """保存当前令牌与相位。"""
        self.current_token = token
        self.phase = TurnPhase.IDLE

    def advance_phase(self, phase: TurnPhase) -> None:
        """更新观测相位。"""
        self.phase = phase

    def raise_if_aborted(self) -> None:
        """测试宿主不中止。"""
        return None

    def raise_if_token_invalid(self, token: TurnToken) -> None:
        """测试宿主不淘汰令牌。"""
        return None


class RoleAgentIntegrationTest(unittest.IsolatedAsyncioTestCase):
    """工具 schema 进入模型请求并跨工具循环保留。"""

    async def test_role_agent_invokes_compaction_with_history_snapshot_count(self):
        """RoleAgent 在公共回合路径传入快照历史数量与显式回合身份。"""
        requests = []

        def compact(request):
            """记录压缩请求并保持原上下文。"""
            requests.append(request)
            total = sum(len(message.content) for message in request.build.messages)
            report = CompactionReport(False, "spy", total, total)
            return CompactionResult(request.build, report)

        role = Role(RoleCard("x"))
        role.apply(
            RolePatch(
                history=(HistoryEntry("observation", {"text": "已知"}),)
            )
        )
        role.attach_services(
            RoleServices(
                context=ContextBuilder(compactor=compact),
                provider=MockProvider(),
                store=Mock(),
                hooks=RoleHooks(),
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
            )
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn("react", {"text": "go"}, token, _RoleContractTurnHost(token))
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].history_count, 1)
        self.assertEqual(requests[0].role_id, "x")
        self.assertEqual(requests[0].turn_id, token.turn_id)

    async def test_services_accept_custom_context_pipeline(self):
        """RoleServices 只依赖 ContextPipeline 协议，可替换上下文实现。"""
        calls: list[str] = []

        class _Pipeline:
            """不依赖默认 builder 的独立上下文实现。"""

            def register(self, contributor):
                """记录来源注册。"""
                calls.append("register")
                return lambda: None

            def build(self, role, intent_kind, trigger, game_view):
                """返回自定义块与尾部 trigger。"""
                calls.append("build")
                return ContextBuild(
                    [
                        ContextBlock(
                            "custom",
                            StabilityTier.VOLATILE,
                            (Message("system", "自定义上下文"),),
                        )
                    ],
                    trigger=(Message("user", trigger["text"]),),
                )

            async def compact(self, build, **kwargs):
                """保持自定义构建结果。"""
                calls.append("compact")
                return build

        role = Role(RoleCard("x"))
        role.attach_services(
            RoleServices(
                context=_Pipeline(),
                provider=MockProvider(),
                store=Mock(),
                hooks=RoleHooks(),
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
            )
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn("react", {"text": "go"}, token, _RoleContractTurnHost(token))
        self.assertEqual(calls, ["build", "compact"])

    async def test_context_build_open_data_reaches_result_router(self):
        """自定义上下文管线写入的开放数据透传到 ResultRouter。"""
        class _Pipeline:
            """在默认 builder 结果上附加开放数据。"""

            def __init__(self) -> None:
                """创建内部默认 builder。"""
                self._inner = ContextBuilder()

            def register(self, contributor):
                """转发来源注册。"""
                return self._inner.register(contributor)

            def build(self, role, intent_kind, trigger, game_view):
                """构建并附加 trace 数据。"""
                build = self._inner.build(role, intent_kind, trigger, game_view)
                build.data["trace"] = "x"
                return build

            async def compact(self, build, **kwargs):
                """转发默认压缩。"""
                return await self._inner.compact(build, **kwargs)

        class _CaptureRouter:
            """记录路由上下文中的开放数据。"""

            def __init__(self) -> None:
                """初始化捕获结果。"""
                self.data = None

            def route(self, context, response):
                """记录 data 并返回空补丁。"""
                self.data = context.data
                return TurnProduct(
                    role_patch=RolePatch(),
                    runtime=RuntimeCommands(say="ok"),
                )

        router = _CaptureRouter()
        role = Role(RoleCard("x"))
        role.attach_services(
            RoleServices(
                context=_Pipeline(),
                provider=MockProvider(),
                store=Mock(),
                hooks=RoleHooks(),
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
                result_router=router,
            )
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn("react", {"text": "go"}, token, _RoleContractTurnHost(token))
        self.assertEqual(router.data, {"trace": "x"})

    async def test_native_tool_schema_and_empty_result_survive_loop(self):
        """原生工具跨轮保留 schema、调用配对，并把空结果回填给模型。"""
        async def ping(call: ToolCall, role_id: str) -> None:
            """没有观察信息，由 agent 补为空工具结果。"""
            return None

        tools = ToolRegistry()
        tools.register(
            "ping",
            ping,
            schema={
                "type": "object",
                "properties": {},
            },
        )
        provider = _ToolProvider()
        card = RoleCard(
            "x",
            "测试",
            "设定",
            tool_config={"allowed": ["ping"]},
        )
        role = Role(card)
        role.attach_services(
            RoleServices(
                context=ContextBuilder(),
                provider=provider,
                store=Mock(),
                hooks=RoleHooks(),
                events=EventStream(),
                game_view_provider=lambda role_id: {},
                effects=default_effect_registry(),
                actions=default_action_registry(),
                tool_gateway=tools,
                tool_schema_provider=tools,
            )
        )
        token = TurnToken("x:1", "x", 1, 0)
        outcome = await role.run_turn(
            "react", {"text": "go"}, token, _RoleContractTurnHost(token)
        )
        self.assertEqual(outcome.model_response.say, "done")
        self.assertEqual(len(provider.requests), 2)
        for request in provider.requests:
            self.assertEqual(request.tools[0]["function"]["name"], "ping")
        assistant, tool_result = provider.requests[1].messages[-2:]
        self.assertEqual(assistant.role, "assistant")
        self.assertEqual(assistant.tool_calls[0].call_id, "call:1")
        self.assertEqual(tool_result.role, "tool")
        self.assertEqual(tool_result.tool_call_id, "call:1")
        self.assertEqual(tool_result.content, "{}")


class AgentJsonSpeak:
    """返回一条带可声明 effect 的结构化台词。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成固定结构化响应。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "structured",
                    "actions": [],
                    "effects": [
                        {"kind": "note", "target": "elder", "data": {"x": 1}}
                    ],
                },
                ensure_ascii=False,
            )
        )


class AgentPlainSpeak:
    """返回传统 agent 风格的纯文本。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成非 JSON 文本。"""
        return LLMResponse(text="普通文本回答")


class AgentUnknownActionSpeak:
    """返回 Runtime 无法解析的动作规格。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成未知动作。"""
        return LLMResponse(
            text=json.dumps(
                {"say": "不应提交", "actions": [{"type": "missing"}]},
                ensure_ascii=False,
            )
        )


class TurnProductTest(unittest.IsolatedAsyncioTestCase):
    """模型输出经过 Role 路由后再由 Runtime 解析和交付。"""

    async def test_default_router_splits_role_patch_and_runtime_commands(self):
        """默认 say→RolePatch.history + Runtime 输出，effect 规格上交 Runtime。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentJsonSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            received = []
            committed = []
            api.register_effect(
                "note",
                lambda node, effect: received.append(effect) or EffectResult(False),
                declarable=True,
            )
            h.events.on_event(HistoryCommitted, committed.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(result.response.say, "structured")
            self.assertEqual(len(result.effects), 1)
            self.assertEqual(received[0].data, {"x": 1})
            dialogue = [
                entry
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "dialogue"
            ]
            self.assertEqual(dialogue[-1].payload, {"say": "structured"})
            self.assertEqual(committed[-1].patch.history[-1], dialogue[-1])
            self.assertGreater(committed[-1].patch.history[-1].seq, 0)
            api.close()

    async def test_plain_text_defaults_to_say(self):
        """纯文本默认整体作为 say，不进入 fallback。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(result.response.say, "普通文本回答")
            self.assertEqual(result.effects, [])
            self.assertEqual(
                h.pipeline.get_role_history("blacksmith")[-1].payload,
                {"say": "普通文本回答"},
            )

    async def test_custom_result_router_controls_role_patch_and_runtime(self):
        """开发者可取消默认历史、改角色卡并指定唯一 Runtime 输出。"""
        class CustomRouter:
            """把模型输出改为角色卡更新与自定义台词。"""

            def route(self, context, response):
                """返回无历史、有角色更新和 Runtime 命令的产品。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(RoleUpdate("update_card", {"persona": "更冷静"}),)
                    ),
                    runtime=RuntimeCommands(say="自定义输出"),
                    notes=("原始输出:" + str(response.say),),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            remove = h.stack.role_api.register_result_router(CustomRouter())
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(result.response.say, "自定义输出")
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").card.persona,
                "更冷静",
            )
            self.assertEqual(
                [entry.kind for entry in h.pipeline.get_role_history("blacksmith")],
                ["observation"],
            )
            remove()

    async def test_custom_role_update_handler_is_applied_at_commit(self):
        """自定义 RoleUpdate 由注册处理器在 Role.apply 提交点调用。"""
        class MoodRouter:
            """把输出转为角色数据更新与空 Runtime 命令。"""

            def route(self, context, response):
                """返回 mood 更新。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(RoleUpdate("mood", {"value": "calm"}),)
                    ),
                    runtime=RuntimeCommands(),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            api = h.pipeline.make_api()

            def set_mood(role, update):
                """通过角色卡白名单写开放数据。"""
                role.update_card({"data": {"mood": update.data["value"]}})

            api.register_role_update("mood", set_mood)
            h.stack.role_api.register_result_router(MoodRouter())
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").card.data["mood"],
                "calm",
            )
            api.close()

    async def test_role_apply_rolls_back_card_history_and_seq_on_save_failure(self):
        """保存失败时角色卡、策略、历史与 seq 全部回到提交前。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            roles = h.pipeline.roles
            before_history = roles.history("blacksmith")
            before_seq = roles.last_seq("blacksmith")
            before_view = roles.view("blacksmith")
            role_patch = RolePatch(
                history=(HistoryEntry("dialogue", {"say": "不会落盘"}),),
                updates=(RoleUpdate("update_card", {"persona": "不会生效"}),),
            )
            with patch.object(
                h.store, "save", side_effect=OSError("disk full")
            ):
                with self.assertRaises(OSError):
                    roles.apply("blacksmith", role_patch)
            self.assertEqual(roles.history("blacksmith"), before_history)
            self.assertEqual(roles.last_seq("blacksmith"), before_seq)
            self.assertEqual(roles.view("blacksmith"), before_view)

    async def test_unknown_role_update_aborts_without_commit(self):
        """未知 RoleUpdate 使提交失败，不写历史、不发输出。"""
        class UnknownRouter:
            """返回未注册的角色更新。"""

            def route(self, context, response):
                """返回未知 update。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(RoleUpdate("missing", {}),)
                    ),
                    runtime=RuntimeCommands(say="不应输出"),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            h.stack.role_api.register_result_router(UnknownRouter())
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNone(result)
            self.assertEqual(aborted[-1].reason, "commit_failed")
            self.assertEqual(
                [entry.kind for entry in h.pipeline.get_role_history("blacksmith")],
                ["observation"],
            )

    async def test_runtime_decode_failure_aborts_before_role_commit(self):
        """Runtime 动作规格解析失败时不写 RolePatch、不输出。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentUnknownActionSpeak(), save_dir=directory)
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNone(result)
            self.assertEqual(aborted[-1].reason, "runtime_product_invalid")
            self.assertEqual(
                [entry.kind for entry in h.pipeline.get_role_history("blacksmith")],
                ["observation"],
            )

    async def test_custom_response_parse_replaces_model_format(self):
        """角色可用自定义 ResponseParse 接管原始文本格式。"""
        class XmlResponseParse:
            """把 <say>...</say> 解析为模型中间响应。"""

            def schema(self, actions, effects, tools):
                """返回文本协议提示。"""
                return {"format": "<say>text</say>"}

            def parse(self, raw, native_calls=()):
                """解析简单 XML 台词。"""
                text = raw.strip()
                if not text.startswith("<say>") or not text.endswith("</say>"):
                    raise ResponseParseError("invalid xml")
                return ModelResponse(say=text[5:-6])

        class XmlSpeak:
            """返回 XML 台词。"""

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """生成 XML。"""
                return LLMResponse(text="<say>xml台词</say>")

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(XmlSpeak(), save_dir=directory)
            h.stack.role_api.register_response_parse(XmlResponseParse())
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertEqual(result.response.say, "xml台词")


    async def test_precommit_policy_cannot_change_turn_identity(self):
        """S11 可改写产品内容，但不能替换角色、令牌或票据身份。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            h.stack.api.register_precommit_policy(
                lambda turn: replace(turn, role_id="other")
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                intent="reply",
            )
            self.assertIsNone(result)
            self.assertEqual(
                aborted[-1].reason,
                "precommit_identity_changed",
            )


class StatusError(Exception):
    """模拟带 HTTP 状态码的 provider 错误。"""

    def __init__(self, status: int) -> None:
        """保存模拟的 HTTP 状态码。"""
        super().__init__(f"status {status}")
        self.status_code = status


class OpenAICompatProviderTest(unittest.IsolatedAsyncioTestCase):
    """默认 OpenAI 实现的请求参数与响应边界。"""

    async def test_request_data_and_timeout_reach_sdk(self):
        """开放参数与超时透传到 chat completions。"""
        captured = {}

        class Completions:
            """记录 SDK 调用参数。"""

            async def create(self, **kwargs):
                """返回最小合法响应。"""
                captured.update(kwargs)
                message = SimpleNamespace(content="ok", tool_calls=None)
                return SimpleNamespace(
                    model="model-x",
                    usage=SimpleNamespace(model_dump=lambda: {"total_tokens": 1}),
                    choices=[SimpleNamespace(message=message)],
                )

        provider = OpenAICompatProvider.__new__(OpenAICompatProvider)
        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=Completions())
        )
        provider._model = "fallback"
        provider._json_mode = False
        response = await provider.complete(
            LLMRequest(
                messages=[Message("user", "hi")],
                timeout_seconds=1.5,
                max_tokens=10,
                data={"top_p": 0.2},
            )
        )
        self.assertEqual(response.text, "ok")
        self.assertEqual(captured["timeout"], 1.5)
        self.assertEqual(captured["top_p"], 0.2)
        self.assertEqual(captured["max_tokens"], 10)

    async def test_empty_choices_are_rejected(self):
        """空 choices 明确报错，不触发无意义重试。"""

        class Completions:
            """返回空选择列表。"""

            async def create(self, **kwargs):
                """构造非法服务响应。"""
                return SimpleNamespace(
                    model="model-x",
                    usage=None,
                    choices=[],
                )

        provider = OpenAICompatProvider.__new__(OpenAICompatProvider)
        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=Completions())
        )
        provider._model = "fallback"
        provider._json_mode = False
        with self.assertRaisesRegex(ValueError, "空 choices"):
            await provider.complete(LLMRequest(messages=[]))


class ClassificationTest(unittest.TestCase):
    """provider 错误是否可重试的分类。"""

    def test_non_retryable_statuses(self):
        """客户端错误状态不可重试。"""
        for s in (400, 401, 403, 404, 422):
            self.assertFalse(is_retryable(StatusError(s)))

    def test_retryable_statuses(self):
        """限流与服务端错误可重试。"""
        for s in (429, 500, 502, 503):
            self.assertTrue(is_retryable(StatusError(s)))

    def test_quota_message_non_retryable(self):
        """额度耗尽消息不可重试。"""
        self.assertFalse(is_retryable(Exception("insufficient quota")))

    def test_unknown_transient_retryable(self):
        """未知连接瞬断默认可重试。"""
        self.assertTrue(is_retryable(Exception("connection reset")))

    def test_programming_errors_not_retryable(self):
        """编程错误不可重试。"""
        self.assertFalse(is_retryable(TypeError("bad shape")))
        self.assertFalse(is_retryable(ValueError("bad value")))


class RoutingProviderTest(unittest.IsolatedAsyncioTestCase):
    """模型名路由与默认回退。"""

    async def test_routes_by_request_model_and_preserves_request(self):
        """命名模型走对应 provider，未知模型回退默认且原样转发。"""

        class RecordingProvider:
            """记录收到的请求并返回标识响应。"""

            def __init__(self, name):
                """保存 provider 标识与请求列表。"""
                self.name = name
                self.requests = []

            async def complete(self, request):
                """记录请求并返回模型标识。"""
                self.requests.append(request)
                return LLMResponse(text=self.name, model=self.name)

        default = RecordingProvider("default")
        cheap = RecordingProvider("cheap")
        router = RoutingProvider(default, {"cheap-model": cheap})
        routed = LLMRequest(messages=[], model="cheap-model", max_tokens=32)
        fallback = LLMRequest(messages=[], model="unknown")
        self.assertEqual((await router.complete(routed)).text, "cheap")
        self.assertEqual((await router.complete(fallback)).text, "default")
        self.assertIs(cheap.requests[0], routed)
        self.assertIs(default.requests[0], fallback)

    async def test_unknown_model_uses_configured_default_model(self):
        """配置回退模型后，未知模型名被归一化再转发。"""

        class RecordingProvider:
            """记录默认 provider 收到的请求。"""

            def __init__(self):
                """初始化请求列表。"""
                self.requests = []

            async def complete(self, request):
                """记录请求并返回空响应。"""
                self.requests.append(request)
                return LLMResponse(text="ok")

        default = RecordingProvider()
        router = RoutingProvider(default, default_model="fallback-model")
        await router.complete(LLMRequest(messages=[], model="unknown"))
        self.assertEqual(default.requests[0].model, "fallback-model")


class RetryingProviderTest(unittest.IsolatedAsyncioTestCase):
    """重试包装器行为。"""

    async def test_retries_then_succeeds(self):
        """连续瞬时失败后成功。"""
        calls = {"n": 0}

        class Flaky:
            """前两次 503，第三次成功的 provider。"""

            async def complete(self, request):
                """模拟不稳定服务。"""
                calls["n"] += 1
                if calls["n"] < 3:
                    raise StatusError(503)
                return LLMResponse(text="ok")

        provider = RetryingProvider(Flaky(), max_retries=3, base_delay=0.001)
        resp = await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(resp.text, "ok")
        self.assertEqual(calls["n"], 3)

    async def test_non_retryable_raises_immediately(self):
        """不可重试错误只调用一次。"""
        calls = {"n": 0}

        class Auth:
            """始终返回 401 的 provider。"""

            async def complete(self, request):
                """模拟认证失败。"""
                calls["n"] += 1
                raise StatusError(401)

        provider = RetryingProvider(Auth(), max_retries=3, base_delay=0.001)
        with self.assertRaises(StatusError):
            await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(calls["n"], 1)

    async def test_total_timeout_covers_retries_and_backoff(self):
        """请求总预算耗尽后不再发起新尝试。"""

        class Slow:
            """始终阻塞的 provider。"""

            async def complete(self, request):
                """模拟慢请求。"""
                await asyncio.sleep(1)
                return LLMResponse(text="late")

        provider = RetryingProvider(Slow(), max_retries=3, base_delay=0.01)
        with self.assertRaises(asyncio.TimeoutError):
            await provider.complete(
                LLMRequest(messages=[], timeout_seconds=0.01)
            )
