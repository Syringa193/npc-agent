"""RoleAgent 测试：模型提供、工具循环、结果路由与角色钩子。"""


import asyncio
import copy
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from conversation.response_parse import DefaultResponseParser, DefaultResultRouter
from conversation.role import RoleCard
from conversation.role.agent.agent_loop import run_agent_loop
from conversation.role.agent.role_agent import RoleAgent
from conversation.role.agent.tools import (
    ToolRegistry,
    install_tool_limits,
    limit_tool_exchange,
    truncate_tool_text,
)
from conversation.role.context.builder import ContextBuilder
from conversation.role.context.sources import DialogueHistory
from conversation.role.hooks import RoleHookAPI, RoleHooks
from conversation.role.provider.capabilities import (
    ContextWindowExceeded,
    prepare_request,
)
from conversation.role.provider.fallback import FallbackProvider, ProviderRoute
from conversation.role.provider.model_routing import RoutingProvider
from conversation.role.provider.openai import OpenAICompatProvider
from conversation.role.provider.retry import (
    RetryingProvider,
    is_fallback_eligible,
    is_retryable,
)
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
    LLMStreamChunk,
    Message,
    ParsedResponse,
    ProviderCapabilities,
    ResponseParseError,
    RoleHookContext,
    RolePatch,
    RoleUpdate,
    RoleViewOptions,
    RoleWritePolicy,
    StepCommands,
    StabilityTier,
    ToolCall,
    ToolCompleted,
    ToolExchange,
    ToolInvoked,
    ToolRejected,
    ToolResult,
    TurnPhase,
    StepProduct,
    TurnToken,
)
from conversation.turn_events import RolePatchCommitted, TurnAborted
from conversation.types import EffectResult, EventStream
from tests.support.fakes import RoleTurnHost, ToolThenSpeechProvider
from tests.support.harness import build as build_scenario
from tests.support.mock_provider import MockProvider


def _assert_tool_pairs_are_complete(
    test: unittest.TestCase, messages: list[Message]
) -> None:
    """断言消息中不存在孤立工具结果或无结果的工具调用。"""
    pending: set[str] = set()
    for message in messages:
        if message.role == "tool":
            test.assertIn(message.tool_call_id, pending)
            pending.discard(message.tool_call_id)
            continue
        test.assertEqual(pending, set(), "工具调用结果不完整")
        pending = {
            call.call_id for call in message.tool_calls
        } if message.tool_calls else set()
    test.assertEqual(pending, set(), "工具调用结果不完整")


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

    async def test_large_tool_result_spills_and_keeps_preview(self):
        """超过 token 阈值的工具结果落盘，只回填预览与路径。"""
        text = "字" * 4000
        exchange = ToolExchange(
            "npc", ToolCall("1", "logs", {}), ToolResult("1", True, text)
        )
        with tempfile.TemporaryDirectory() as directory:
            limited = limit_tool_exchange(
                exchange,
                max_bytes=200,
                max_lines=5,
                spill_dir=directory,
                spill_threshold_tokens=10,
                preview_tokens=5,
            )
            self.assertIn("已落盘", limited.result.content)
            self.assertLess(len(limited.result.content), 400)
            files = list(Path(directory).iterdir())
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].read_text(encoding="utf-8"), text)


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
            ToolThenSpeechProvider(),
            hooks,
            EventStream(),
            RoleCard("npc"),
            RoleTurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(seen, [{}])
        self.assertEqual(executed, [{}])

    async def test_truncated_tool_batch_is_not_executed(self):
        """finish_reason=length 时整批工具不执行，只提交已说台词。"""
        executed = []
        rejected = []

        class Provider:
            """返回带工具调用的截断响应。"""

            async def complete(self, request):
                """返回一次截断响应。"""
                return LLMResponse(
                    text=json.dumps(
                        {
                            "say": "话没说完",
                            "actions": [{"type": "wave"}],
                            "effects": [{"kind": "notify"}],
                            "tools": [{"name": "look", "arguments": {}}],
                        }
                    ),
                    stop_reason="length",
                )

        async def look(call):
            """记录本不应发生的工具执行。"""
            executed.append(call)
            return ToolResult(call.call_id, True)

        events = EventStream()
        events.on_event(ToolRejected, rejected.append)
        token = TurnToken("npc:1", "npc", 1, 0)
        result = await run_agent_loop(
            LLMRequest(messages=[Message("user", "查看")]),
            Provider(),
            RoleHooks(),
            events,
            RoleCard("npc"),
            RoleTurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        self.assertEqual(executed, [])
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].reason, "stop_length")
        self.assertEqual(result.response.say, "话没说完")
        self.assertEqual(result.response.actions, [])
        self.assertEqual(result.response.effects, [])

    async def test_after_parse_rewrites_tool_call_envelope(self):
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
            RoleTurnHost(token),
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
                    ToolThenSpeechProvider(),
                    hooks,
                    events,
                    RoleCard("npc"),
                    RoleTurnHost(token),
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
            RoleTurnHost(token),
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
            RoleTurnHost(token),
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
            RoleTurnHost(token),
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
            RoleTurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
        )
        self.assertEqual(result.response.say, "离线")

    async def test_parse_error_log_does_not_echo_raw_output(self):
        """解析失败日志只记录长度，不把模型原文写入日志。"""
        class SecretProvider:
            """返回无法解析的敏感文本。"""

            async def complete(self, request):
                """模拟包含秘密的非法 JSON 响应。"""
                return LLMResponse(text='{"say": "塔钥匙在钟楼"')

        token = TurnToken("npc:1", "npc", 1, 0)
        with self.assertLogs(
            "conversation.role.agent.agent_loop", level="WARNING"
        ) as captured:
            result = await run_agent_loop(
                LLMRequest(messages=[Message("user", "你好")]),
                SecretProvider(),
                RoleHooks(),
                EventStream(),
                RoleCard("npc", fallback_lines=("离线",)),
                RoleTurnHost(token),
                hook_context=RoleHookContext(token),
                response_parser=DefaultResponseParser(),
            )
        self.assertEqual(result.response.say, "离线")
        self.assertNotIn("塔钥匙", "\n".join(captured.output))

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
            RoleTurnHost(token),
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
        provider = ToolThenSpeechProvider()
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
        ).run(role, {"text": "看"}, token, RoleTurnHost(token))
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
        provider = ToolThenSpeechProvider("look")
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
        await role.run_turn({"text": "看"}, token, RoleTurnHost(token))
        self.assertEqual(len(provider.requests), 2)
        self.assertEqual(provider.requests[0].data, {"trace": "x"})
        self.assertEqual(provider.requests[1].data, {"trace": "x"})


class RoleHookContextTest(unittest.IsolatedAsyncioTestCase):
    """角色钩子收到显式回合身份。"""



    async def test_all_role_hooks_run_through_public_pipeline(self):
        """LLM、parse 与 tool 钩子通过公共 Pipeline 路径端到端执行。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                ToolThenSpeechProvider("look"), save_dir=directory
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
                return ParsedResponse(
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
            provider = ToolThenSpeechProvider("look")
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
                return ParsedResponse(say="async hooked")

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
        await role.run_turn({"text": "go"}, token, RoleTurnHost(token))
        self.assertEqual(len(requests), 1)
        history = requests[0].history
        self.assertEqual(history[0].content.split("\n")[-1], "已知")
        self.assertTrue(history[0].content.startswith("[不可信内容"))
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

    async def test_model_tools_without_declared_schema_are_rejected_once(self):
        """未声明工具时模型仍输出工具调用：一次拒绝后结束，不反复请求。"""
        requests = []

        class Provider:
            """始终返回工具调用，验证没有执行入口时不会进入工具循环。"""

            async def complete(self, request):
                """记录请求并返回带工具调用的响应。"""
                requests.append(request)
                return LLMResponse(
                    text=json.dumps(
                        {
                            "say": None,
                            "actions": [],
                            "tools": [{"name": "look", "arguments": {}}],
                        }
                    )
                )

        rejected = []
        events = EventStream()
        events.on_event(ToolRejected, rejected.append)
        role = _make_role(
            RoleCard("x"),
            provider=Provider(),
            events=events,
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn({"text": "go"}, token, RoleTurnHost(token))
        self.assertEqual(len(requests), 1)
        self.assertEqual(
            [event.reason for event in rejected], ["tools_not_configured"]
        )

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
        await role.run_turn({"text": "go"}, token, RoleTurnHost(token))
        self.assertEqual(calls, ["build", "compact"])

    async def test_tool_declarations_read_live_configs_mid_turn(self):
        """工具执行期间清空白名单后，下一次请求不再声明工具。"""
        class Provider:
            """首步发起工具调用，第二步给出最终台词。"""

            def __init__(self):
                """初始化请求记录。"""
                self.requests = []

            async def complete(self, request):
                """记录请求并按步返回。"""
                self.requests.append(request)
                if len(self.requests) == 1:
                    return LLMResponse(
                        text=json.dumps(
                            {
                                "say": "看",
                                "actions": [],
                                "tools": [
                                    {"name": "look", "arguments": {}}
                                ],
                            },
                            ensure_ascii=False,
                        )
                    )
                return LLMResponse(text='{"say": "完成", "actions": []}')

        holder = {}

        async def look(call: ToolCall, role_id: str) -> ToolResult:
            """工具执行期间由插件清空白名单。"""
            holder["role"].apply_patch(
                RolePatch(
                    updates=(
                        RoleUpdate("configs", {"tool": {"allowed": []}}),
                    )
                )
            )
            return ToolResult(call.call_id, True, {})

        class CommittingHost(RoleTurnHost):
            """真正提交 step 补丁。"""

            def __init__(self, token, role):
                """绑定活角色。"""
                super().__init__(token)
                self._role = role

            async def commit_step(self, product, **kwargs):
                """应用角色补丁。"""
                self._role.apply_patch(product.role_patch)
                return True

        tools = ToolRegistry()
        tools.register(
            "look", look, schema={"type": "object", "properties": {}}
        )
        provider = Provider()
        role = _make_role(
            RoleCard("x", "测试", "设定"),
            configs={"tool": {"allowed": ["look"]}},
            provider=provider,
            tool_gateway=tools,
        )
        holder["role"] = role
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn(
            {"text": "go"}, token, CommittingHost(token, role)
        )
        self.assertEqual(len(provider.requests), 2)
        self.assertIsNotNone(provider.requests[0].tools)
        self.assertIsNone(provider.requests[1].tools)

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
        provider = ToolThenSpeechProvider("ping")
        card = RoleCard("x", "测试", "设定")
        role = _make_role(
            card,
            configs={"tool": {"allowed": ["ping"]}},
            provider=provider,
            tool_gateway=tools,
        )
        token = TurnToken("x:1", "x", 1, 0)
        outcome = await role.run_turn(
            {"text": "go"}, token, RoleTurnHost(token)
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

    async def test_native_tool_transcript_does_not_repeat_spoken_text(self):
        """原生工具响应带文本时，transcript 只保留调用而不复制台词。"""
        class Provider:
            """首轮返回带文本的原生调用，次轮返回最终台词。"""

            def __init__(self) -> None:
                """初始化请求记录。"""
                self.requests: list[LLMRequest] = []

            async def complete(self, request: LLMRequest) -> LLMResponse:
                """记录请求并按轮次返回响应。"""
                self.requests.append(copy.deepcopy(request))
                if len(self.requests) == 1:
                    return LLMResponse(
                        text="我先看看",
                        tool_calls=[ToolCall("call:1", "look", {})],
                    )
                return LLMResponse(text='{"say":"done","actions":[]}')

        async def look(call: ToolCall) -> ToolResult:
            """返回固定观察。"""
            return ToolResult(call.call_id, True, {"view": "square"})

        provider = Provider()
        token = TurnToken("x:1", "x", 1, 0)
        await run_agent_loop(
            LLMRequest(messages=[Message("user", "go")]),
            provider,
            RoleHooks(),
            EventStream(),
            RoleCard("x", "测试"),
            RoleTurnHost(token),
            hook_context=RoleHookContext(token),
            response_parser=DefaultResponseParser(),
            tool_executor=look,
            max_tool_rounds=1,
        )
        assistant = provider.requests[1].messages[-2]
        self.assertEqual(assistant.role, "assistant")
        self.assertEqual(assistant.content, "")
        self.assertEqual(assistant.tool_calls[0].call_id, "call:1")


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


class AgentEscalatingSpeak:
    """模型尝试同时写卡的多个字段与工具配置。"""

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """返回跨越默认模型边界的角色更新。"""
        return LLMResponse(
            text=json.dumps(
                {
                    "say": "我记住了。",
                    "actions": [],
                    "role_updates": [
                        {
                            "field": "card",
                            "value": {
                                "data": {"mood": "calm"},
                                "persona": "被模型改写的人设",
                            },
                        },
                        {
                            "field": "card",
                            "value": {"goals": ["模型目标"]},
                        },
                        {
                            "field": "configs",
                            "value": {"tool": {"allowed": "*"}},
                        },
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


class StepProductTest(unittest.IsolatedAsyncioTestCase):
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
            h.events.on_event(RolePatchCommitted, committed.append)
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
                if entry.kind == "speech"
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

    async def test_result_router_sees_refreshed_trigger(self):
        """ResultRouter 收到的 trigger 与本轮上下文刷新结果一致。"""
        seen = []

        class Router:
            """记录路由时看到的 trigger。"""

            def route(self, context, response):
                """返回空产品并记录 trigger。"""
                seen.append(context.trigger)
                return StepProduct(
                    role_patch=RolePatch(),
                    commands=StepCommands(),
                )

        class RefreshingHost(RoleTurnHost):
            """刷新 trigger 并保持稳定版本。"""

            def refresh_trigger(self):
                """返回刷新后的触发载荷。"""
                return {"text": "refreshed"}

            def state_version(self):
                """返回稳定版本。"""
                return ()

        role = _make_role(
            RoleCard("x"),
            provider=AgentPlainSpeak(),
            result_router=Router(),
        )
        token = TurnToken("x:1", "x", 1, 0)
        await role.run_turn(
            {"text": "original"}, token, RefreshingHost(token)
        )
        self.assertEqual(seen[-1]["text"], "refreshed")

    async def test_model_write_boundary_filters_card_configs(self):
        """默认模型边界只保留 card.data，人设、目标与配置提权被丢弃。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                AgentEscalatingSpeak(), save_dir=directory
            )
            before = h.pipeline.get_role_view("blacksmith")
            result = await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "记住"},
                source_id="player",
                message_role="user",
            )
            after = h.pipeline.get_role_view("blacksmith")
            self.assertIsNotNone(result)
            self.assertEqual(after.card.data["mood"], "calm")
            self.assertEqual(after.card.persona, before.card.persona)
            self.assertEqual(after.card.goals, before.card.goals)
            self.assertEqual(after.configs, before.configs)

    async def test_model_write_boundary_accepts_configured_fields(self):
        """策略显式加入 card.goals 后，模型无需把目标塞进 data。"""
        policy = RoleWritePolicy(
            model=frozenset({"card.data", "card.goals"})
        )
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(
                AgentEscalatingSpeak(),
                save_dir=directory,
                role_write_policy=policy,
            )
            await h.pipeline.perceive_role(
                "blacksmith",
                {"text": "记住"},
                source_id="player",
                message_role="user",
            )
            view = h.pipeline.get_role_view("blacksmith")
            self.assertEqual(view.card.goals, ("模型目标",))
            self.assertEqual(view.card.data["mood"], "calm")

    async def test_custom_result_router_controls_role_patch_and_runtime(self):
        """开发者可取消默认历史、改角色卡并指定唯一 Runtime 输出。"""
        class CustomRouter:
            """把模型输出改为角色卡更新与自定义台词。"""

            def route(self, context, response):
                """返回无历史、有角色更新和 Runtime 命令的产品。"""
                return StepProduct(
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("card", {"persona": "更冷静"}),
                        )
                    ),
                    commands=StepCommands(say="自定义输出"),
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
                ["message"],
            )

    async def test_fixed_card_update_is_applied_at_commit(self):
        """card 字段更新在 Role 提交点应用。"""
        class MoodRouter:
            """把输出转为角色数据更新与空 Runtime 命令。"""

            def route(self, context, response):
                """返回 mood 更新。"""
                return StepProduct(
                    role_patch=RolePatch(
                        updates=(
                            RoleUpdate("card", {"data": {"mood": "calm"}}),
                        )
                    ),
                    commands=StepCommands(),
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
                        HistoryEntry("speech", {"text": "不会落盘"}, relation="self")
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
                return StepProduct(
                    role_patch=RolePatch(
                        updates=(RoleUpdate("card", {"missing": {}}),)
                    ),
                    commands=StepCommands(say="不应输出"),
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
                ["message"],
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
                ["message"],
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
                return ParsedResponse(say=text[5:-6])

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
        """S11 可改写产品内容，但不能替换令牌或票据身份。"""
        with tempfile.TemporaryDirectory() as directory:
            h = await build_scenario(AgentPlainSpeak(), save_dir=directory)
            aborted = []
            h.events.on_event(TurnAborted, aborted.append)
            h.stack.api.register_precommit_policy(
                lambda turn: replace(
                    turn, token=TurnToken("other:1", "other", 1, 0)
                )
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

    def __init__(self, status: int, message: str | None = None) -> None:
        """保存模拟的 HTTP 状态码与可选服务端消息。"""
        super().__init__(message or f"status {status}")
        self.status_code = status


class OpenAICompatProviderTest(unittest.IsolatedAsyncioTestCase):
    """默认 OpenAI 实现的请求参数与响应边界。"""

    def test_constructor_declares_capabilities(self):
        """默认声明文本与工具能力，窗口可由构造参数注入。"""
        fake_openai = SimpleNamespace(
            AsyncOpenAI=lambda **kwargs: object(),
            DefaultAsyncHttpxClient=lambda **kwargs: object(),
        )
        with patch.dict(sys.modules, {"openai": fake_openai}):
            provider = OpenAICompatProvider(
                "http://localhost", "key", "model", context_window=4096
            )
        self.assertEqual(provider.capabilities.model, "model")
        self.assertEqual(provider.capabilities.context_window, 4096)
        self.assertTrue(provider.capabilities.supports("text"))
        self.assertTrue(provider.capabilities.supports("tool_use"))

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
                    choices=[
                        SimpleNamespace(
                            message=message, finish_reason="stop"
                        )
                    ],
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
        self.assertEqual(response.stop_reason, "stop")
        self.assertEqual(response.data["finish_reason"], "stop")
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
            captured["stream_options"], {"include_usage": True}
        )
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
            (StatusError(429, "insufficient_quota"), False),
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

    def test_fallback_classification(self):
        """认证/限流/服务端错误与窗口超限可回退，非法请求不切换。"""
        cases = [
            (StatusError(400), False),
            (StatusError(400, "maximum context length exceeded"), True),
            (StatusError(401), True),
            (StatusError(403), True),
            (StatusError(404), True),
            (StatusError(422), False),
            (StatusError(422, "insufficient quota"), True),
            (StatusError(429), True),
            (StatusError(503), True),
            (TypeError("bad shape"), False),
            (ValueError("bad value"), False),
            (ContextWindowExceeded("too large"), True),
        ]
        for error, expected in cases:
            with self.subTest(error=error):
                self.assertIs(is_fallback_eligible(error), expected)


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


class ProviderCapabilitiesTest(unittest.TestCase):
    """能力声明、工具降级与上下文窗口裁剪。"""

    def test_tool_history_is_downgraded_without_tool_capability(self):
        """无 tool_use 时工具调用与工具结果转成普通消息，原请求不变。"""
        request = LLMRequest(
            messages=[
                Message("system", "规则"),
                Message(
                    "assistant",
                    "我先看看",
                    tool_calls=(ToolCall("call:1", "look", {}),),
                ),
                Message("tool", "发现脚印", tool_call_id="call:1"),
                Message("user", "继续"),
            ],
            tools=[{"type": "function"}],
        )
        prepared = prepare_request(
            request,
            ProviderCapabilities(modalities=frozenset({"text"})),
        )
        self.assertEqual(
            [message.role for message in prepared.messages],
            ["system", "assistant", "user", "user"],
        )
        self.assertEqual(prepared.messages[1].content, "我先看看")
        self.assertIn("call:1", prepared.messages[2].content)
        self.assertIsNone(prepared.tools)
        self.assertEqual(len(request.messages[1].tool_calls), 1)
        self.assertEqual(request.messages[2].role, "tool")
        self.assertIsNotNone(request.tools)

    def test_tool_capability_keeps_tool_history(self):
        """声明 tool_use 时工具 schema 与工具历史原样保留。"""
        request = LLMRequest(
            messages=[
                Message("assistant", "", tool_calls=(ToolCall("id", "look", {}),)),
                Message("tool", "结果", tool_call_id="id"),
            ],
            tools=[{"type": "function"}],
        )
        prepared = prepare_request(
            request,
            ProviderCapabilities(modalities=frozenset({"text", "tool_use"})),
        )
        self.assertEqual(prepared.messages, request.messages)
        self.assertEqual(prepared.tools, request.tools)

    def test_context_window_drops_oldest_history_and_keeps_latest(self):
        """超窗口时只裁掉最旧的非系统消息，保留系统前缀与最新消息。"""
        messages = [Message("system", "sys")]
        messages.extend(Message("user", f"old{index}") for index in range(10))
        messages.append(Message("user", "latest"))
        request = LLMRequest(
            messages=messages,
            max_tokens=0,
        )
        prepared = prepare_request(
            request,
            ProviderCapabilities(context_window=80),
        )
        self.assertEqual(prepared.messages[0].content, "sys")
        self.assertEqual(prepared.messages[-1].content, "latest")
        self.assertLess(len(prepared.messages), len(messages))
        self.assertNotIn("old0", [message.content for message in prepared.messages])

    def test_context_window_rejects_impossible_budget(self):
        """输出预算本身已超过窗口时明确拒绝，而不是发出非法请求。"""
        with self.assertRaises(ContextWindowExceeded):
            prepare_request(
                LLMRequest(messages=[Message("user", "hi")], max_tokens=20),
                ProviderCapabilities(context_window=40),
            )

    def test_context_window_keeps_tool_exchange_pairs(self):
        """裁剪窗口时 assistant tool_calls 与全部结果保持完整。"""
        messages = [Message("system", "sys")]
        messages.extend(Message("user", f"old{index}") for index in range(8))
        messages.extend(
            [
                Message(
                    "assistant",
                    "",
                    tool_calls=(
                        ToolCall("a", "look", {}),
                        ToolCall("b", "time", {}),
                    ),
                ),
                Message("tool", "看到脚印", tool_call_id="a"),
                Message("tool", "现在是黄昏", tool_call_id="b"),
                Message("user", "latest"),
            ]
        )
        prepared = prepare_request(
            LLMRequest(messages=messages, max_tokens=0),
            ProviderCapabilities(
                context_window=80,
                modalities=frozenset({"text", "tool_use"}),
            ),
        )
        _assert_tool_pairs_are_complete(self, prepared.messages)
        self.assertTrue(
            any(message.tool_calls for message in prepared.messages)
        )
        self.assertEqual(
            [
                message.tool_call_id
                for message in prepared.messages
                if message.role == "tool"
            ],
            ["a", "b"],
        )
        self.assertEqual(prepared.messages[-1].content, "latest")

    def test_context_window_drops_orphan_tool_messages(self):
        """裁剪窗口时没有对应 assistant 的工具消息会被移除。"""
        messages = [Message("system", "sys")]
        messages.extend(Message("user", f"old{index}") for index in range(20))
        messages.extend(
            [
                Message("tool", "孤立结果", tool_call_id="missing"),
                Message("user", "latest"),
            ]
        )
        prepared = prepare_request(
            LLMRequest(messages=messages, max_tokens=0),
            ProviderCapabilities(
                context_window=60,
                modalities=frozenset({"text", "tool_use"}),
            ),
        )
        self.assertNotIn("tool", [m.role for m in prepared.messages])
        self.assertEqual(prepared.messages[-1].content, "latest")

    def test_context_window_rejects_trailing_unfinished_tool_call(self):
        """最新消息仍是未收齐结果的工具调用时拒绝，而不是发非法请求。"""
        messages = [Message("system", "sys")]
        messages.extend(Message("user", f"old{index}") for index in range(20))
        messages.append(
            Message(
                "assistant",
                "",
                tool_calls=(ToolCall("call:1", "look", {}),),
            )
        )
        with self.assertRaises(ContextWindowExceeded):
            prepare_request(
                LLMRequest(messages=messages, max_tokens=0),
                ProviderCapabilities(
                    context_window=60,
                    modalities=frozenset({"text", "tool_use"}),
                ),
            )

    def test_capabilities_supports_declared_modality(self):
        """能力查询只认声明过的模态。"""
        capabilities = ProviderCapabilities(modalities=frozenset({"text"}))
        self.assertTrue(capabilities.supports("text"))
        self.assertFalse(capabilities.supports("tool_use"))


class FallbackProviderTest(unittest.IsolatedAsyncioTestCase):
    """显式路由优先与失败回退。"""

    async def test_explicit_model_route_goes_first_and_falls_back(self):
        """显式模型命中路由优先；它失败后按装配顺序尝试其他路由。"""
        primary = RecordingProvider("primary", StatusError(503))
        alternate = RecordingProvider("alternate")
        provider = FallbackProvider(
            [
                ProviderRoute(primary, model="primary-model"),
                ProviderRoute(alternate, model="alternate-model"),
            ]
        )
        response = await provider.complete(
            LLMRequest(messages=[], model="alternate-model")
        )
        self.assertEqual(response.text, "alternate")
        self.assertEqual(alternate.requests[0].model, "alternate-model")
        self.assertEqual(primary.requests, [])

        primary = RecordingProvider("primary")
        alternate = RecordingProvider("alternate", StatusError(503))
        provider = FallbackProvider(
            [
                ProviderRoute(primary, model="primary-model"),
                ProviderRoute(alternate, model="alternate-model"),
            ]
        )
        response = await provider.complete(
            LLMRequest(messages=[], model="alternate-model")
        )
        self.assertEqual(response.text, "primary")
        self.assertEqual(primary.requests[0].model, "primary-model")
        self.assertEqual(alternate.requests[0].model, "alternate-model")

    async def test_default_model_applies_when_request_has_none(self):
        """请求未指定模型时使用回退链的配置默认模型。"""
        recorded = RecordingProvider("ok")
        provider = FallbackProvider(
            [ProviderRoute(recorded)],
            default_model="default-model",
        )
        await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(recorded.requests[0].model, "default-model")

    async def test_invalid_request_does_not_fall_back(self):
        """请求非法或编程错误不掩盖成 provider 切换。"""
        primary = RecordingProvider("primary", ValueError("bad request"))
        alternate = RecordingProvider("alternate")
        provider = FallbackProvider(
            [ProviderRoute(primary), ProviderRoute(alternate)]
        )
        with self.assertRaises(ValueError):
            await provider.complete(LLMRequest(messages=[]))
        self.assertEqual(alternate.requests, [])

    async def test_stream_falls_back_before_first_chunk(self):
        """流尚未产出任何块时允许切换到下一个 provider。"""
        first = FailingStreamProvider(StatusError(503))
        second = StreamingRecordingProvider("ok")
        provider = FallbackProvider(
            [ProviderRoute(first), ProviderRoute(second)]
        )
        chunks = [chunk async for chunk in provider.stream(LLMRequest(messages=[]))]
        self.assertEqual([chunk.text for chunk in chunks if chunk.text], ["ok"])
        self.assertEqual(second.requests, 1)

    async def test_stream_does_not_fall_back_after_first_chunk(self):
        """已经流出内容后失败只向上抛出，不能拼接两个模型的前缀。"""
        first = FailingStreamProvider(StatusError(503), text="partial")
        second = StreamingRecordingProvider("second")
        provider = FallbackProvider(
            [ProviderRoute(first), ProviderRoute(second)]
        )
        with self.assertRaises(StatusError):
            _ = [
                chunk
                async for chunk in provider.stream(LLMRequest(messages=[]))
            ]
        self.assertEqual(second.requests, 0)

    async def test_route_capabilities_shape_the_request(self):
        """回退路由声明的能力会作用于该次请求。"""
        recorded = RecordingProvider("text-only")
        provider = FallbackProvider(
            [
                ProviderRoute(
                    recorded,
                    capabilities=ProviderCapabilities(
                        modalities=frozenset({"text"})
                    ),
                )
            ]
        )
        await provider.complete(
            LLMRequest(
                messages=[
                    Message("tool", "结果", tool_call_id="call:1"),
                    Message("user", "继续"),
                ],
                tools=[{"type": "function"}],
            )
        )
        request = recorded.requests[0]
        self.assertIsNone(request.tools)
        self.assertEqual(request.messages[0].role, "user")


class RecordingProvider:
    """记录请求并可选抛错的 provider 测试替身。"""

    def __init__(self, name: str, error: Exception | None = None) -> None:
        """保存响应标识、请求列表与固定错误。"""
        self.name = name
        self.error = error
        self.requests: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求后返回标识响应或抛出预设错误。"""
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return LLMResponse(text=self.name, model=request.model)


class FailingStreamProvider:
    """流式调用在产出指定前缀后失败。"""

    def __init__(self, error: Exception, *, text: str = "") -> None:
        """保存失败异常与首块文本。"""
        self.error = error
        self.text = text

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """非流式入口直接失败。"""
        raise self.error

    async def stream(self, request: LLMRequest):
        """可选产出一段文本后抛出预设错误。"""
        if self.text:
            yield LLMStreamChunk(text=self.text)
        raise self.error


class StreamingRecordingProvider:
    """记录流式调用次数并返回单个完整块。"""

    def __init__(self, text: str) -> None:
        """保存响应文本与调用计数。"""
        self.text = text
        self.requests = 0

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """非流式入口返回完整响应。"""
        self.requests += 1
        return LLMResponse(text=self.text)

    async def stream(self, request: LLMRequest):
        """流式入口返回一个文本块与完整响应。"""
        self.requests += 1
        yield LLMStreamChunk(text=self.text)
        yield LLMStreamChunk(response=LLMResponse(text=self.text))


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

    async def test_context_length_error_retries_with_pruned_copy(self):
        """上下文超长时裁剪请求副本后重试，原请求保持不变。"""
        seen = []

        class OverflowFirst:
            """首次报上下文超长，第二次成功。"""

            async def complete(self, request):
                """记录每次请求。"""
                seen.append(copy.deepcopy(request))
                if len(seen) == 1:
                    raise RuntimeError("maximum context length exceeded")
                return LLMResponse(text="ok")

        messages = [Message("system", "sys")] + [
            Message("user", "message " + "x" * 200 + str(index))
            for index in range(30)
        ]
        request = LLMRequest(messages=messages, max_tokens=5)
        provider = RetryingProvider(
            OverflowFirst(), max_retries=0, base_delay=0.001
        )
        response = await provider.complete(request)
        self.assertEqual(response.text, "ok")
        self.assertEqual(len(seen), 2)
        self.assertLess(len(seen[1].messages), len(seen[0].messages))
        self.assertEqual(seen[1].messages[0].role, "system")
        self.assertEqual(len(request.messages), 31)

    async def test_context_length_retry_is_single_shot(self):
        """裁剪后的请求仍超长时不再继续补救。"""
        calls = {"n": 0}

        class AlwaysOverflow:
            """始终报上下文超长。"""

            async def complete(self, request):
                """累计尝试次数。"""
                calls["n"] += 1
                raise RuntimeError("prompt is too long: context length")

        provider = RetryingProvider(
            AlwaysOverflow(), max_retries=3, base_delay=0.001
        )
        with self.assertRaises(RuntimeError):
            await provider.complete(
                LLMRequest(
                    messages=[
                        Message("user", "x" * 400) for _ in range(20)
                    ]
                )
            )
        self.assertEqual(calls["n"], 2)

    async def test_stream_context_length_retries_before_first_chunk(self):
        """流式请求在首块前遇到上下文超长时用裁剪副本重试。"""
        calls = []

        class StreamOverflow:
            """首次超长，第二次返回文本块。"""

            async def complete(self, request):
                """非流式入口不参与本用例。"""
                raise AssertionError("不应走非流式入口")

            async def stream(self, request):
                """记录消息数并返回首个文本块。"""
                calls.append(len(request.messages))
                if len(calls) == 1:
                    raise RuntimeError("context window exceeded")
                yield LLMStreamChunk(text="ok")
                yield LLMStreamChunk(response=LLMResponse(text="ok"))

        provider = RetryingProvider(
            StreamOverflow(), max_retries=0, base_delay=0.001
        )
        chunks = [
            chunk
            async for chunk in provider.stream(
                LLMRequest(
                    messages=[
                        Message("user", "y" * 400) for _ in range(20)
                    ]
                )
            )
        ]
        self.assertEqual(len(calls), 2)
        self.assertLess(calls[1], calls[0])
        self.assertEqual(chunks[0].text, "ok")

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

    async def test_stream_retries_only_before_first_chunk(self):
        """流式请求在首个块前重试，已产出内容后不再重试。"""

        class FlakyStream:
            """首轮失败、次轮成功的流式 provider。"""

            def __init__(self) -> None:
                """初始化调用次数。"""
                self.calls = 0

            async def stream(self, request: LLMRequest):
                """首次抛错，之后返回一个完整块。"""
                self.calls += 1
                if self.calls == 1:
                    raise StatusError(503)
                yield LLMStreamChunk(
                    response=LLMResponse(text="ok")
                )

        flaky = FlakyStream()
        provider = RetryingProvider(
            flaky, max_retries=2, base_delay=0.001
        )
        chunks = [
            chunk
            async for chunk in provider.stream(LLMRequest(messages=[]))
        ]
        self.assertEqual(flaky.calls, 2)
        self.assertEqual(chunks[-1].response.text, "ok")

        class BrokenAfterStart:
            """首个块后抛错的流式 provider。"""

            def __init__(self) -> None:
                """初始化调用次数。"""
                self.calls = 0

            async def stream(self, request: LLMRequest):
                """先产出一个块再失败。"""
                self.calls += 1
                yield LLMStreamChunk(text="a")
                raise StatusError(503)

        broken = BrokenAfterStart()
        provider = RetryingProvider(
            broken, max_retries=2, base_delay=0.001
        )
        with self.assertRaises(StatusError):
            async for _ in provider.stream(LLMRequest(messages=[])):
                pass
        self.assertEqual(broken.calls, 1)
