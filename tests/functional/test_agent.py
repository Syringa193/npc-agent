"""RoleAgent 测试：模型提供、工具循环、结果路由与角色钩子。"""


import asyncio
import copy
import json
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from conversation.response_parse import DefaultResponseParser, DefaultResultRouter
from conversation.role import RoleCard
from conversation.role.agent.agent_loop import run_agent_loop
from conversation.role.agent.role_agent import RoleAgent
from conversation.role.agent.tools import (
    ToolRegistry,
    install_tool_limits,
    text_tool_envelope,
    truncate_tool_text,
)
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import DialogueHistory
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.provider.model_routing import RoutingProvider
from conversation.role.provider.openai import OpenAICompatProvider
from conversation.role.provider.retry import RetryingProvider, is_retryable
from conversation.role.role import Role
from conversation.role.store.record_store import MemoryRecordStore
from conversation.role.store.role_store import RoleStore
from conversation.role.types import (
    AssembledContext,
    ContextBlock,
    ContextBuilt,
    HistoryEntry,
    LLMRequest,
    LLMRequestOptions,
    LLMResponse,
    LLMResponseReceived,
    Message,
    ModelResponse,
    ResponseParseError,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    RoleViewOptions,
    RuntimeCommands,
    StabilityTier,
    ToolCall,
    ToolCompleted,
    ToolExchange,
    ToolInvoked,
    ToolRejected,
    ToolResult,
    TurnPhase,
    TurnProduct,
    TurnToken,
)
from conversation.turn_events import HistoryCommitted, TurnAborted
from conversation.types import EffectResult, EventStream
from tests.support.harness import build as build_scenario
from tests.support.mock_provider import MockProvider


def _make_role(
    card: RoleCard,
    *,
    context=None,
    provider=None,
    records=None,
    hooks=None,
    events=None,
    response_parser=None,
    result_router=None,
    **overrides,
) -> Role:
    """创建直接持有所需依赖的角色。"""
    backing = records if records is not None else MemoryRecordStore()
    return Role(
        card,
        context=context if context is not None else ContextBuilder(),
        provider=provider if provider is not None else MockProvider(),
        records=backing,
        role_store=RoleStore(backing),
        hooks=hooks if hooks is not None else RoleHooks(),
        events=events if events is not None else EventStream(),
        response_parser=(
            response_parser
            if response_parser is not None
            else DefaultResponseParser()
        ),
        result_router=(
            result_router if result_router is not None else DefaultResultRouter()
        ),
        **overrides,
    )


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
        for value in ([], "", 0, False):
            with self.subTest(value=value):
                with self.assertRaises(ResponseParseError):
                    DefaultResponseParser().parse(
                        json.dumps(
                            {"tools": [{"name": "look", "arguments": value}]}
                        )
                    )


class ToolSchemaIsolationTest(unittest.TestCase):
    """工具 schema 不与注册方或调用方共享可变结构。"""

    def test_registration_and_reads_use_independent_schema_copies(self):
        """修改输入 schema 或返回的 schema 都不会污染注册表。"""
        schema = {
            "type": "object",
            "properties": {"target": {"type": "string"}},
        }
        registry = ToolRegistry()
        registry.register("look", lambda call, role_id: None, schema=schema)
        schema["properties"]["target"]["type"] = "number"
        returned = registry.schemas()
        self.assertEqual(
            returned[0]["function"]["parameters"]["properties"]["target"]["type"],
            "string",
        )
        returned[0]["function"]["parameters"]["properties"]["target"][
            "type"
        ] = "boolean"
        self.assertEqual(
            registry.schemas()[0]["function"]["parameters"]["properties"]["target"][
                "type"
            ],
            "string",
        )


class StreamProjectionTest(unittest.TestCase):
    """默认解析器的增量 say 投影。"""

    def test_json_say_is_extracted_across_arbitrary_chunks(self):
        """顶层 say 逐字符到达也能解码转义并忽略嵌套同名字段。"""
        payload = '{"actions": [{"say": "nested"}], "say": "a\\nb\\u4f60"}'
        projector = DefaultResponseParser().stream_projection()
        self.assertIsNotNone(projector)
        pieces = [projector.feed(char) for char in payload]
        self.assertEqual("".join(pieces), "a\nb你")

    def test_plain_text_is_emitted_incrementally(self):
        """纯文本模式直接输出增量，不受 JSON 扫描器影响。"""
        projector = DefaultResponseParser().stream_projection()
        self.assertIsNotNone(projector)
        self.assertEqual(projector.feed("你"), "你")
        self.assertEqual(projector.feed("好"), "好")

    def test_code_fence_is_skipped_before_json(self):
        """代码围栏内的 JSON 仍只投影 say 内容。"""
        projector = DefaultResponseParser().stream_projection()
        self.assertIsNotNone(projector)
        pieces = [projector.feed(char) for char in '```json\n{"say": "hi"}```']
        self.assertEqual("".join(pieces), "hi")


class ToolOutputLimitTest(unittest.IsolatedAsyncioTestCase):
    """工具文本同时受字节与行数约束。"""

    async def test_tool_output_limits_and_failure_passthrough(self):
        """工具文本按字节与行数裁剪，失败结果保持原样。"""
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

        hooks = RoleHooks()
        api = RoleHookAPI(hooks)
        install_tool_limits(api, max_bytes=100, max_lines=1, retain="tail")
        context = RoleHookContext(TurnToken("t", "npc", 1, 0))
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


class ToolLoopBoundaryTest(unittest.IsolatedAsyncioTestCase):
    """工具调用身份、失败观测与单批额度保持一致。"""

    def test_duplicate_call_ids_are_rejected(self):
        """文本与原生工具协议都拒绝重复 id。"""
        parser = DefaultResponseParser()
        for call_id in ("same", "tool:0"):
            with self.subTest(call_id=call_id):
                with self.assertRaises(ResponseParseError):
                    parser.parse(
                        json.dumps(
                            {
                                "tools": [
                                    {"name": "look", "call_id": call_id},
                                    {"name": "look", "call_id": call_id},
                                ],
                            }
                        )
                    )
        with self.assertRaises(ResponseParseError):
            parser.parse(
                "", (ToolCall("same", "look"), ToolCall("same", "look"))
            )

    async def test_before_tool_call_receives_an_isolated_snapshot(self):
        """闸门改写调用不会影响实际执行参数。"""
        executed = []
        seen = []

        async def look(call):
            """记录实际执行参数。"""
            executed.append(copy.deepcopy(call.arguments))
            return ToolResult(call.call_id, True, {})

        def gate(context, call_context):
            """记录并尝试改写闸门快照。"""
            seen.append(copy.deepcopy(call_context.call.arguments))
            call_context.call.arguments["target"] = "mutated"
            return True

        hooks = RoleHooks()
        hooks.on_before_tool_call(gate)
        token = TurnToken("npc:1", "npc", 1, 0)
        await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            _ToolThenSpeechProvider(),
            hooks,
            EventStream(),
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(seen, [{}])
        self.assertEqual(executed, [{}])

    def test_text_tool_envelope_uses_field_value_updates(self):
        """文本工具信封按当前 RoleUpdate 形状序列化角色更新。"""
        envelope = json.loads(
            text_tool_envelope(
                ModelResponse(
                    say=None,
                    tool_calls=[ToolCall("1", "look")],
                    role_updates=[
                        RoleUpdate("card", {"data": {"mood": "calm"}})
                    ],
                )
            )
        )
        self.assertEqual(
            envelope["role_updates"],
            [{"field": "card", "value": {"data": {"mood": "calm"}}}],
        )

    async def test_after_parse_rewrites_text_tool_envelope(self):
        """hook 改写调用参数后，assistant 声明与实际执行使用同一调用。"""
        requests = []
        executed = []

        class Provider:
            """返回文本工具信封与最终台词。"""

            async def complete(self, request):
                """记录每次请求。"""
                requests.append(request)
                if len(requests) == 1:
                    return LLMResponse(
                        text=json.dumps(
                            {
                                "say": None,
                                "actions": [],
                                "tools": [{"name": "look", "arguments": {}}],
                            }
                        )
                    )
                return LLMResponse(text='{"say":"done","actions":[]}')

        async def look(call):
            """记录实际执行参数。"""
            executed.append(call)
            return ToolResult(call.call_id, True)

        def rewrite(context, response):
            """改写工具参数，并保留自动调用 id。"""
            if response.tool_calls:
                response.tool_calls = [ToolCall("hooked", "look", {"target": "new"})]
            return response

        hooks = RoleHooks()
        hooks.on_after_parse(rewrite)
        token = TurnToken("npc:1", "npc", 1, 0)
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            Provider(),
            hooks,
            EventStream(),
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        envelope = json.loads(requests[1].messages[1].content)
        self.assertEqual(envelope["tools"][0]["call_id"], "hooked")
        self.assertEqual(envelope["tools"][0]["arguments"], {"target": "new"})
        self.assertEqual(executed[0].call_id, "hooked")
        self.assertEqual(result.response.say, "done")

    async def test_failed_tools_pass_through_after_hook(self):
        """超时与异常产生完成事实，并统一进入后置变换。"""
        for failure in ("timeout", "error"):
            with self.subTest(failure=failure):
                events = EventStream()
                completed = []
                rejected = []
                after = []

                async def broken(call):
                    """模拟超时或普通异常。"""
                    if failure == "timeout":
                        await asyncio.sleep(1)
                    raise RuntimeError("boom")

                def record_after(context, exchange):
                    """记录后置 hook 收到的失败结果。"""
                    after.append(exchange.result.error)
                    return exchange

                hooks = RoleHooks()
                hooks.on_after_tool_call(record_after)
                events.on_event(ToolCompleted, completed.append)
                events.on_event(ToolRejected, rejected.append)
                token = TurnToken("npc:1", "npc", 1, 0)
                await run_agent_loop(
                    LLMRequest(messages=[Message("user", "查看")]),
                    _ToolThenSpeechProvider(),
                    hooks,
                    events,
                    RoleCard("npc"),
                    _TurnHost(token),
                    hook_context=RoleHookContext(token),
                    response_parser=DefaultResponseParser(),
                    tool_executor=broken,
                    max_tool_rounds=1,
                    tool_timeout_seconds=0.01,
                )
                self.assertEqual(after, [f"tool_{failure}"])
                self.assertEqual(len(completed), 1)
                self.assertEqual(rejected, [])

    async def test_batch_limit_rejects_excess_without_execution(self):
        """单批超额调用回填拒绝结果，但不执行工具。"""
        requests = []
        executed = []
        rejected = []

        class Provider:
            """一轮返回两个调用，次轮返回台词。"""

            async def complete(self, request):
                """记录模型请求。"""
                requests.append(request)
                if len(requests) == 1:
                    return LLMResponse(
                        text="",
                        tool_calls=[
                            ToolCall("1", "look"),
                            ToolCall("2", "look"),
                        ],
                    )
                return LLMResponse(text='{"say":"done","actions":[]}')

        async def look(call):
            """记录实际执行调用。"""
            executed.append(call.call_id)
            return ToolResult(call.call_id, True)

        events = EventStream()
        events.on_event(ToolRejected, rejected.append)
        token = TurnToken("npc:1", "npc", 1, 0)
        await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            Provider(),
            RoleHooks(),
            events,
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
            max_tool_calls_per_round=1,
        )
        self.assertEqual(executed, ["1"])
        self.assertEqual(rejected[0].reason, "tool_batch_limit")
        self.assertIn("tool_batch_limit", requests[1].messages[-1].content)

    async def test_provider_cannot_mutate_persistent_request_data(self):
        """provider 对请求嵌套 data 的修改不会污染下一轮请求。"""
        seen = []
        data = {"nested": {"value": "original"}}

        class Provider:
            """先请求工具，并篡改当前请求。"""

            async def complete(self, request):
                """记录下一轮数据并篡改本次请求。"""
                seen.append(copy.deepcopy(request.data))
                request.data["nested"]["value"] = "mutated"
                if len(seen) == 1:
                    return LLMResponse(text="", tool_calls=[ToolCall("1", "look")])
                return LLMResponse(text='{"say":"done","actions":[]}')

        async def look(call):
            """返回空观察。"""
            return ToolResult(call.call_id, True)

        token = TurnToken("npc:1", "npc", 1, 0)
        await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")], data=data),
            Provider(),
            RoleHooks(),
            EventStream(),
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(seen, [data, data])
        self.assertEqual(data["nested"]["value"], "original")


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
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(result.response.say, "完成")
        self.assertEqual(tool_calls[0].arguments, {"target": "原值"})
        self.assertIn("原结果", requests[1].messages[-1].content)
        self.assertNotIn("被篡改", requests[1].messages[-1].content)

    async def test_invalid_provider_response_falls_back(self):
        """provider 违反返回合同时走降级，不中断整个回合。"""
        class InvalidProvider:
            """返回非法对象。"""

            async def complete(self, request):
                """模拟有缺陷的自定义 provider。"""
                return None

        token = TurnToken("npc:1", "npc", 1, 0)
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "你好")]),
            InvalidProvider(),
            RoleHooks(),
            EventStream(),
            RoleCard("npc", fallback_lines=("离线",)),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
        )
        self.assertEqual(result.response.say, "离线")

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
            RoleCard("npc"),
            _TurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(result.usage, {"total_tokens": 7})
        self.assertEqual(result.response.say, "……")


class ToolLoopDecisionTest(unittest.IsolatedAsyncioTestCase):
    """插件可在工具回填后结束循环，避免无意义追加请求。"""

    async def test_finish_after_tool_batch_skips_next_request_and_routes_model(self):
        """继续闸门拒绝后保留响应、清空工具调用并应用模型路由。"""
        self.assertFalse(hasattr(LLMRequestOptions(), "messages"))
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

        def route_request(context, options):
            """为每次模型请求设置显式路由与输出上限。"""
            return replace(options, model="cheap", max_tokens=64)

        hooks.on_before_llm_request(route_request)
        role = _make_role(
            RoleCard("npc"),
            configs={"tool": {"allowed": ["look"]}},
            provider=provider,
            hooks=hooks,
            tool_gateway=tools,
        )
        token = TurnToken("npc:1", "npc", 1, 0)
        outcome = await RoleAgent(
            context_builder=ContextBuilder(),
            llm_provider=provider,
            role_hooks=hooks,
            events=EventStream(),
            records=MemoryRecordStore(),
            tool_gateway=tools,
            response_parser=DefaultResponseParser(),
            result_router=DefaultResultRouter(),
        ).run(role, {"text": "看"}, token, _TurnHost(token))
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

        def set_once(context, options):
            """只在首轮写入扩展数据。"""
            nonlocal calls
            if calls == 0:
                options.data["trace"] = "x"
            calls += 1
            return options

        hooks.on_before_llm_request(set_once)
        role = _make_role(
            RoleCard("npc"),
            configs={"tool": {"allowed": ["look"]}},
            provider=provider,
            hooks=hooks,
            tool_gateway=tools,
        )
        token = TurnToken("npc:1", "npc", 1, 0)
        await role.run_turn({"text": "看"}, token, _RoleContractTurnHost(token))
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(provider.requests[0].data, {"trace": "x"})
        self.assertEqual(provider.requests[1].data, {"trace": "x"})


class RoleHookContextTest(unittest.IsolatedAsyncioTestCase):
    """角色钩子收到显式回合身份。"""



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
                    role_updates=response.role_updates,
                    tool_calls=response.tool_calls,
                    data=response.data,
                )

            h.stack.role_api.on_before_llm_request(capture("before_llm"))
            h.stack.role_api.on_after_parse(rewrite_response)
            h.stack.role_api.on_before_tool_call(allow_tool)
            h.stack.role_api.on_after_tool_call(capture("after_tool"))
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "看看"},
                message_role="user",
            )
            self.assertIsNotNone(result)
            self.assertEqual(result.response.say, "hooked")
            self.assertIn("before_llm", seen)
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

            async def route_request(context, options):
                """异步设置模型路由并记录调用。"""
                seen.append("before_llm")
                return replace(options, model="cheap")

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
                message_role="user",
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

    async def test_role_agent_invokes_compaction_with_history_snapshot(self):
        """RoleAgent 在公共回合路径把历史快照与预算交给压缩策略。"""
        requests = []
        seen = []

        def compact(request):
            """记录压缩请求并返回替换后的历史消息。"""
            requests.append(request)
            return (
                Message(
                    "system",
                    "compacted",
                    tool_calls=(ToolCall("1", "look", {"value": "original"}),),
                ),
            )

        hooks = RoleHooks()
        hooks.on_after_context_build(lambda context, build: seen.append(build))
        events = EventStream()

        def mutate_context(event):
            """修改事件中的工具参数，尝试污染实际上下文。"""
            event.blocks[0].messages[0].tool_calls[0].arguments["value"] = "mutated"

        events.on_event(ContextBuilt, mutate_context)

        builder = ContextBuilder(compactor=compact)
        builder.register(DialogueHistory())
        role = _make_role(
            RoleCard("x"),
            context=builder,
            hooks=hooks,
            events=events,
        )
        role.apply_patch(
            RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("observation", {"text": "已知"})
                    ),
                )
            )
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn({"text": "go"}, token, _RoleContractTurnHost(token))
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            requests[0].history, (Message("system", "已知"),)
        )
        self.assertIsNone(requests[0].max_chars)
        self.assertEqual(seen[0].blocks[0].messages[0].content, "compacted")
        self.assertEqual(
            seen[0].blocks[0].messages[0].tool_calls[0].arguments["value"],
            "original",
        )

    async def test_role_hides_tool_schema_without_gateway(self):
        """没有工具网关时不向模型声明工具。"""
        role = _make_role(RoleCard("x"))
        schema = role.response_schema()
        self.assertEqual(schema["properties"]["tools"]["items"], {"type": "object"})

    async def test_zero_tool_rounds_hides_tool_schema(self):
        """max_rounds=0 同时关闭工具声明与工具执行入口。"""
        tools = ToolRegistry()
        tools.register("look", lambda call, role_id: None)
        role = _make_role(
            RoleCard("x"),
            configs={"tool": {"allowed": ["look"], "max_rounds": 0}},
            tool_gateway=tools,
        )
        self.assertEqual(role.tool_schemas(), [])
        schema = role.response_schema()
        self.assertEqual(schema["properties"]["tools"]["items"], {"type": "object"})

    async def test_role_accepts_custom_context_pipeline(self):
        """Role 只依赖 ContextProtocol 协议，可替换上下文实现。"""
        calls: list[str] = []

        class _Pipeline:
            """不依赖默认 builder 的独立上下文实现。"""

            def register(self, contributor):
                """记录来源注册。"""
                calls.append("register")
                return lambda: None

            def build(
                self,
                role,
                trigger,
                message_role="system",
                *,
                history_exclude_seq=0,
            ):
                """返回自定义块与尾部 trigger。"""
                calls.append("build")
                return AssembledContext(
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

        role = _make_role(RoleCard("x"), context=_Pipeline())
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn({"text": "go"}, token, _RoleContractTurnHost(token))
        self.assertEqual(calls, ["build", "compact"])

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
        card = RoleCard("x", "测试", "设定")
        role = _make_role(
            card,
            configs={"tool": {"allowed": ["ping"]}},
            provider=provider,
            tool_gateway=tools,
        )
        token = TurnToken("x:1", "x", 1, 0)
        outcome = await role.run_turn(
            {"text": "go"}, token, _RoleContractTurnHost(token)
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


class AgentMoodSpeak:
    """返回一条可声明角色状态更新。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """生成固定角色更新。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "我放心了。",
                    "actions": [],
                    "role_updates": [
                        {
                            "field": "card",
                            "value": {"data": {"mood": "calm"}},
                        }
                    ],
                },
                ensure_ascii=False,
            )
        )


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
        """默认 say→history RoleUpdate + Runtime 输出，effect 规格上交 Runtime。"""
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
                message_role="user",
            )
            self.assertEqual(result.response.say, "structured")
            self.assertEqual(len(result.effects), 1)
            self.assertEqual(received[0].data, {"x": 1})
            dialogue = [
                entry
                for entry in h.pipeline.get_role_history("blacksmith")
                if entry.kind == "dialogue"
            ]
            self.assertEqual(dialogue[-1].payload, {"text": "structured"})
            history_update = next(
                update
                for update in committed[-1].patch.updates
                if update.field == "history"
            )
            self.assertEqual(history_update.value[-1], dialogue[-1])
            self.assertGreater(history_update.value[-1].seq, 0)
            api.close()

    async def test_declarable_role_update_commits_and_rebuilds(self):
        """模型角色更新经白名单提交，并在重开后从快照恢复。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentMoodSpeak(), save_dir=directory)
            api = h.pipeline.make_api()
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "安全了"},
                source_id="player",
                message_role="user",
            )
            self.assertIsNotNone(result)
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").card.data["mood"],
                "calm",
            )
            await h.pipeline.close_role("blacksmith")
            await h.pipeline.open_role(
                next(card for card in h.cards if card.id == "blacksmith")
            )
            self.assertEqual(
                h.pipeline.get_role_view("blacksmith").card.data["mood"],
                "calm",
            )
            api.close()


    async def test_custom_result_router_controls_role_patch_and_runtime(self):
        """开发者可取消默认历史、改角色卡并指定唯一 Runtime 输出。"""
        class CustomRouter:
            """把模型输出改为角色卡更新与自定义台词。"""

            def route(self, context, response):
                """返回无历史、有角色更新和 Runtime 命令的产品。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("card", {"persona": "更冷静"}),
                        )
                    ),
                    runtime=RuntimeCommands(say="自定义输出"),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                AgentPlainSpeak(),
                save_dir=directory,
                result_router=CustomRouter(),
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                message_role="user",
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

    async def test_fixed_card_update_is_applied_at_commit(self):
        """card 字段更新在 Role 提交点应用。"""
        class MoodRouter:
            """把输出转为角色数据更新与空 Runtime 命令。"""

            def route(self, context, response):
                """返回 mood 更新。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("card", {"data": {"mood": "calm"}}),
                        )
                    ),
                    runtime=RuntimeCommands(),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                AgentPlainSpeak(),
                save_dir=directory,
                result_router=MoodRouter(),
            )
            api = h.pipeline.make_api()
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                message_role="user",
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
            before_view = roles.view(
                "blacksmith", RoleViewOptions(include_history=True)
            )
            role_patch = RolePatch(
                updates=(
                    RoleUpdate("history",
                        HistoryEntry("dialogue", {"text": "不会落盘"})
                    ),
                    RoleUpdate("card", {"persona": "不会生效"}),
                )
            )
            with patch.object(
                h.store, "append_many", side_effect=OSError("disk full")
            ):
                with self.assertRaises(OSError):
                    roles.apply("blacksmith", role_patch)
            self.assertEqual(
                roles.view("blacksmith", RoleViewOptions(include_history=True)),
                before_view,
            )

    async def test_unknown_role_update_aborts_without_commit(self):
        """未知 RoleUpdate 使提交失败，不写历史、不发输出。"""
        class UnknownRouter:
            """返回未注册的角色更新。"""

            def route(self, context, response):
                """返回未知 update。"""
                return TurnProduct(
                    role_patch=RolePatch(
                        updates=(RoleUpdate("card", {"missing": {}}),)
                    ),
                    runtime=RuntimeCommands(say="不应输出"),
                )

        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                AgentPlainSpeak(),
                save_dir=directory,
                result_router=UnknownRouter(),
            )
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                message_role="user",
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
                message_role="user",
            )
            self.assertIsNone(result)
            self.assertEqual(aborted[-1].reason, "runtime_product_invalid")
            self.assertEqual(
                [entry.kind for entry in h.pipeline.get_role_history("blacksmith")],
                ["observation"],
            )

    async def test_custom_response_parse_replaces_model_format(self):
        """装配期可注入自定义 ResponseParser 接管原始文本格式。"""
        class XmlResponseParser:
            """把 <say>...</say> 解析为模型中间响应。"""

            def schema(self, tools):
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
            h = await build_scenario(
                XmlSpeak(),
                save_dir=directory,
                response_parser=XmlResponseParser(),
            )
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "go"},
                source_id="player",
                message_role="user",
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
                message_role="user",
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

        class EmptyCompletions:
            """返回空选择列表。"""

            async def create(self, **kwargs):
                """构造非法服务响应。"""
                return SimpleNamespace(
                    model="model-x",
                    usage=None,
                    choices=[],
                )

        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=EmptyCompletions())
        )
        with self.assertRaisesRegex(ValueError, "空 choices"):
            await provider.complete(LLMRequest(messages=[]))

    async def test_stream_accumulates_text_and_tool_arguments(self):
        """流式块逐段产出文本，并把跨块工具参数拼成完整调用。"""
        captured = {}

        class Chunks:
            """按顺序返回文本、工具与 usage 块。"""

            def __init__(self) -> None:
                """构造最小流式块。"""
                self.items = iter(
                    [
                        SimpleNamespace(
                            model="model-x",
                            usage=None,
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(
                                        content="he", tool_calls=None
                                    )
                                )
                            ],
                        ),
                        SimpleNamespace(
                            model="model-x",
                            usage=None,
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(
                                        content="llo", tool_calls=None
                                    )
                                )
                            ],
                        ),
                        SimpleNamespace(
                            model="model-x",
                            usage=None,
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(
                                        content=None,
                                        tool_calls=[
                                            SimpleNamespace(
                                                index=0,
                                                id="call:1",
                                                function=SimpleNamespace(
                                                    name="look",
                                                    arguments='{"target"',
                                                ),
                                            )
                                        ],
                                    )
                                )
                            ],
                        ),
                        SimpleNamespace(
                            model="model-x",
                            usage=None,
                            choices=[
                                SimpleNamespace(
                                    delta=SimpleNamespace(
                                        content=None,
                                        tool_calls=[
                                            SimpleNamespace(
                                                index=0,
                                                id=None,
                                                function=SimpleNamespace(
                                                    name="",
                                                    arguments=': "gate"}',
                                                ),
                                            )
                                        ],
                                    )
                                )
                            ],
                        ),
                        SimpleNamespace(
                            model="model-x",
                            usage=SimpleNamespace(
                                model_dump=lambda: {"total_tokens": 3}
                            ),
                            choices=[],
                        ),
                    ]
                )

            def __aiter__(self):
                """返回自身作为异步迭代器。"""
                return self

            async def __anext__(self):
                """逐个返回流式块。"""
                try:
                    return next(self.items)
                except StopIteration:
                    raise StopAsyncIteration

        class Completions:
            """记录流式请求参数。"""

            async def create(self, **kwargs):
                """返回预置流。"""
                captured.update(kwargs)
                return Chunks()

        provider = OpenAICompatProvider.__new__(OpenAICompatProvider)
        provider._client = SimpleNamespace(
            chat=SimpleNamespace(completions=Completions())
        )
        provider._model = "fallback"
        provider._json_mode = False
        chunks = [chunk async for chunk in provider.stream(LLMRequest(messages=[]))]
        self.assertTrue(captured["stream"])
        self.assertEqual(
            [chunk.text for chunk in chunks if chunk.text], ["he", "llo"]
        )
        final = chunks[-1].response
        self.assertEqual(final.text, "hello")
        self.assertEqual(final.usage, {"total_tokens": 3})
        self.assertEqual(
            final.tool_calls,
            [ToolCall("call:1", "look", {"target": "gate"})],
        )


class ClassificationTest(unittest.TestCase):
    """provider 错误是否可重试的分类。"""

    def test_retry_classification(self):
        """状态码、额度消息、瞬断与编程错误按同一合同分类。"""
        cases = [
            (StatusError(400), False),
            (StatusError(401), False),
            (StatusError(403), False),
            (StatusError(404), False),
            (StatusError(422), False),
            (StatusError(429), True),
            (StatusError(500), True),
            (StatusError(502), True),
            (StatusError(503), True),
            (Exception("insufficient quota"), False),
            (Exception("connection reset"), True),
            (TypeError("bad shape"), False),
            (ValueError("bad value"), False),
        ]
        for error, expected in cases:
            with self.subTest(error=error):
                self.assertIs(is_retryable(error), expected)


class RoutingProviderTest(unittest.IsolatedAsyncioTestCase):
    """模型名路由与默认回退。"""

    async def test_routes_by_request_model_and_applies_default(self):
        """命名模型走对应 provider，未知模型按配置回退且原样转发。"""

        class RecordingProvider:
            """记录收到的请求并返回标识响应。"""

            def __init__(self, name="default"):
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

        configured = RecordingProvider()
        fallback_router = RoutingProvider(
            configured, default_model="fallback-model"
        )
        await fallback_router.complete(LLMRequest(messages=[], model="unknown"))
        self.assertEqual(configured.requests[0].model, "fallback-model")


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

    async def test_retry_attempts_receive_independent_requests(self):
        """一次失败尝试对请求的修改不能污染后续重试。"""
        seen = []

        class Flaky:
            """篡改请求后首次失败，次轮成功。"""

            async def complete(self, request):
                """记录嵌套数据并修改当前请求。"""
                seen.append(copy.deepcopy(request.data))
                request.messages[0] = Message("user", "mutated")
                request.data["nested"]["value"] = "mutated"
                if len(seen) == 1:
                    raise StatusError(503)
                return LLMResponse(text="ok")

        request = LLMRequest(
            messages=[Message("user", "original")],
            data={"nested": {"value": "original"}},
        )
        await RetryingProvider(Flaky(), max_retries=1, base_delay=0.001).complete(
            request
        )
        self.assertEqual(seen[0], seen[1])
        self.assertEqual(request.messages[0].content, "original")
        self.assertEqual(request.data["nested"]["value"], "original")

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
