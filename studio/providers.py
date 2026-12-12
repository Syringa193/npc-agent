"""Studio 的 provider 构造：离线演示、固定脚本与环境变量真实模型。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

from pipeline import (
    LLMRequest,
    LLMResponse,
    ProviderProtocol,
    build_openai_provider,
)
from studio.project import ProviderSpec


def _role_name(messages: list[Any]) -> str:
    """从系统消息的角色卡里取名字；找不到时返回空串。"""
    for message in messages:
        if getattr(message, "role", "") != "system":
            continue
        for line in str(getattr(message, "content", "")).splitlines():
            if line.startswith("名字："):
                return line[3:].strip()
    return ""


def _scripted_line(
    line: str, aliases: dict[str, str]
) -> tuple[str | None, str]:
    """把 `角色名 | 台词` 拆成规范角色 id 与台词；不识别时保持原行。"""
    prefix, separator, body = line.partition("|")
    if not separator:
        return None, line
    canonical = aliases.get(prefix.strip())
    if not canonical or not body.strip():
        return None, line
    return canonical, body.strip()


def _scripted_aliases(
    role_names: dict[str, str] | None,
) -> tuple[dict[str, str], dict[str, str]]:
    """构建台词前缀别名与请求显示名映射。

    scripted 只能从角色卡里的显示名识别请求来源，所以显示名必须唯一且不能
    与其他角色 id 冲突；role id 前缀始终可用并映射到自身。冲突在装配期直接
    报错，避免多个角色悄悄共用同一条台词队列。
    """
    if not role_names:
        return {}, {}
    role_ids = set(role_names)
    owners: dict[str, list[str]] = {}
    for role_id, name in role_names.items():
        display = (name or role_id).strip() or role_id
        owners.setdefault(display, []).append(role_id)
    aliases = {role_id: role_id for role_id in role_names}
    name_to_id: dict[str, str] = {}
    problems: list[str] = []
    for display, ids in owners.items():
        if len(ids) > 1:
            problems.append(f"显示名 {display!r} 重复（{', '.join(ids)}）")
            continue
        owner = ids[0]
        if display in role_ids and display != owner:
            problems.append(f"显示名 {display!r} 与角色 id 冲突")
            continue
        aliases.setdefault(display, owner)
        name_to_id[display] = owner
    if problems:
        raise ValueError(
            "scripted provider 要求角色显示名唯一: " + "；".join(problems)
        )
    return aliases, name_to_id


class StudioMockProvider:
    """Studio 演示用离线 provider；规则只服务工作台试玩。

    回复按角色名做稳定变体并带上名字，便于确认环境事件、事实与通道确实
    投递到了预期角色；它只验证链路，不验证内容质量。
    """

    _TOOL_HINTS = ("看看", "查看", "周围", "观察", "look")
    _QUESTION_REPLIES = (
        "这件事我还需要再想想。",
        "让我先理一理，再回答你。",
        "你问得突然，我得想想。",
    )
    _COMMENT_REPLIES = (
        "嗯，我听见了。",
        "这话我记下了。",
        "我明白你的意思。",
    )

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """按最后一条输入生成合法 JSON；工具结果直接转成文本。"""
        messages = request.messages
        name = _role_name(messages)
        if any(m.content.startswith("[工具结果") for m in messages):
            return self._envelope(self._speak(name, "（看了看）没什么异常。"), request)
        last = messages[-1] if messages else None
        last_user = next(
            (m.content for m in reversed(messages) if m.role == "user"), ""
        )
        prompt = last_user or (
            last.content
            if last is not None and "[本轮触发]" in last.content
            else ""
        )
        if any(hint in prompt.lower() for hint in self._TOOL_HINTS):
            return LLMResponse(
                text=json.dumps(
                    {
                        "say": None,
                        "actions": [],
                        "tools": [{"name": "look", "arguments": {}}],
                    },
                    ensure_ascii=False,
                ),
                model="studio-mock",
            )
        if "?" in prompt or "？" in prompt:
            say = self._pick(name, self._QUESTION_REPLIES)
        elif prompt:
            say = self._pick(name, self._COMMENT_REPLIES)
        else:
            say = "（沉默）"
        return self._envelope(self._speak(name, say), request)

    @staticmethod
    def _pick(name: str, replies: tuple[str, ...]) -> str:
        """按角色名稳定选择变体，保证同一角色每次演示一致。"""
        index = sum(ord(char) for char in name) % len(replies)
        return replies[index]

    @staticmethod
    def _speak(name: str, text: str) -> str:
        """给 mock 台词加角色前缀，让不同角色的输出可直接区分。"""
        return f"{name}：{text}" if name else text

    @staticmethod
    def _envelope(say: str, request: LLMRequest) -> LLMResponse:
        """生成纯文本响应信封，并附带可演示的估算 usage。"""
        prompt_tokens = max(
            1,
            sum(len(message.content) for message in request.messages) // 4,
        )
        completion_tokens = max(1, len(say) // 4)
        return LLMResponse(
            text=json.dumps({"say": say, "actions": []}, ensure_ascii=False),
            model="studio-mock",
            usage={
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        )


class SpeechOnlyProvider:
    """把任意 provider 响应收敛为纯文本信封。"""

    def __init__(self, inner: ProviderProtocol) -> None:
        """保存被包装的 provider。"""
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        """透传观测属性，例如脚本 provider 的请求记录。"""
        return getattr(self._inner, name)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """调用内层 provider 并移除动作、效果与工具。"""
        response = await self._inner.complete(request)
        say: str | None
        used_tools = bool(response.tool_calls)
        try:
            payload = json.loads(response.text)
        except (json.JSONDecodeError, TypeError):
            say = response.text.strip() or None
        else:
            raw = payload.get("say") if isinstance(payload, dict) else None
            say = raw if isinstance(raw, str) or raw is None else str(raw)
            used_tools = used_tools or bool(
                payload.get("tools") if isinstance(payload, dict) else None
            )
        if say is None and used_tools:
            say = "我暂时没有更多信息。"
        envelope = json.dumps(
            {"say": say, "actions": [], "effects": [], "tools": []},
            ensure_ascii=False,
        )
        return LLMResponse(
            text=envelope,
            model=response.model,
            usage=dict(response.usage),
        )


class ScriptedProvider:
    """按角色或全局顺序返回固定台词的离线 provider，并保留请求供断言。

    `responses` 每行可用 `角色名 | 台词` 指定说话者；未带可识别前缀的行
    进入共享序列。角色 id 与唯一显示名都可作为前缀，角色之间互不共享游标。
    """

    def __init__(
        self,
        responses: tuple[str, ...],
        *,
        role_names: dict[str, str] | None = None,
    ) -> None:
        """按角色拆分脚本并初始化各自游标。"""
        aliases, name_to_id = _scripted_aliases(role_names)
        shared: list[str] = []
        by_role: dict[str, list[str]] = {}
        for line in responses:
            canonical, body = _scripted_line(line, aliases)
            if canonical is None:
                shared.append(line)
            else:
                by_role.setdefault(canonical, []).append(body)
        if not shared and not by_role:
            shared = list(responses)
        self._shared = tuple(shared)
        self._by_role = {
            role_id: tuple(lines) for role_id, lines in by_role.items()
        }
        self._name_to_id = name_to_id
        self._indices: dict[str, int] = {}
        self._shared_index = 0
        self._fallback = tuple(
            body for lines in by_role.values() for body in lines
        ) or responses
        self._fallback_index = 0
        self.requests: list[LLMRequest] = []

    def _next_response(self, role_id: str | None) -> str:
        """按角色游标取下一句；共享序列与全局回退依次兜底。"""
        queue = self._by_role.get(role_id) if role_id else None
        if queue:
            index = self._indices.get(role_id, 0)
            self._indices[role_id] = index + 1
            return queue[index % len(queue)]
        if self._shared:
            response = self._shared[
                self._shared_index % len(self._shared)
            ]
            self._shared_index += 1
            return response
        response = self._fallback[
            self._fallback_index % len(self._fallback)
        ]
        self._fallback_index += 1
        return response

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """记录请求并返回该角色或共享序列的下一句脚本。"""
        self.requests.append(request)
        role_id = self._name_to_id.get(_role_name(request.messages))
        response = self._next_response(role_id)
        stripped = response.strip()
        text = (
            stripped
            if stripped.startswith("{")
            else json.dumps(
                {"say": response, "actions": [], "effects": [], "tools": []},
                ensure_ascii=False,
            )
        )
        return LLMResponse(text=text, model="studio-scripted")


class ConfiguredProvider:
    """用 Studio 项目配置覆盖单次请求的模型与温度默认值。"""

    def __init__(self, inner: ProviderProtocol, *, model: str, temperature: float) -> None:
        """保存内层 provider 与项目配置。"""
        self._inner = inner
        self._model = model
        self._temperature = temperature

    def __getattr__(self, name: str) -> Any:
        """透传观测属性与可选生命周期方法。"""
        return getattr(self._inner, name)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        """应用项目模型与温度后调用内层 provider。"""
        request = replace(
            request,
            model=self._model or request.model,
            temperature=self._temperature,
        )
        return await self._inner.complete(request)


def build_usage_pricer(pricing: dict[str, dict[str, float]]):
    """把 Studio 项目价格表转换为 runtime 的 usage 计费函数。

    价格表键是模型名或 `default`/`*`；未命中模型时返回 0。OpenAI 风格的
    prompt_tokens 包含缓存读取，需要先扣除缓存命中再按输入价计费。
    """
    if not pricing:
        return None
    default = dict(pricing.get("default") or pricing.get("*") or {})

    def price(model: str, usage: dict[str, Any]) -> float:
        """按每百万 token 价格换算一次请求成本。"""
        table = pricing.get(model) or default
        if not table:
            return 0.0
        prompt = float(
            usage.get("prompt_tokens", usage.get("input_tokens", 0)) or 0
        )
        completion = float(
            usage.get(
                "completion_tokens", usage.get("output_tokens", 0)
            )
            or 0
        )
        cache_read = float(
            usage.get(
                "cache_read_input_tokens",
                usage.get("cache_read_tokens", 0),
            )
            or 0
        )
        cache_write = float(
            usage.get(
                "cache_creation_input_tokens",
                usage.get("cache_write_tokens", 0),
            )
            or 0
        )
        uncached = (
            max(0.0, prompt - cache_read)
            if "prompt_tokens" in usage
            else prompt
        )
        total = (
            uncached * float(table.get("input_per_million", 0.0))
            + completion * float(table.get("output_per_million", 0.0))
            + cache_read * float(table.get("cache_read_per_million", 0.0))
            + cache_write * float(table.get("cache_write_per_million", 0.0))
        )
        return round(max(0.0, total) / 1_000_000, 8)

    return price


def build_provider(
    spec: ProviderSpec,
    *,
    speech_only: bool = False,
    role_names: dict[str, str] | None = None,
) -> ProviderProtocol:
    """按项目配置构造 provider；真实密钥只从环境变量读取。"""
    if spec.kind == "mock":
        provider: ProviderProtocol = StudioMockProvider()
    elif spec.kind == "scripted":
        provider = ScriptedProvider(spec.responses, role_names=role_names)
    elif spec.kind == "openai":
        provider = ConfiguredProvider(
            build_openai_provider(
                json_mode=True,
                modalities=spec.modalities or None,
                context_window=spec.context_window,
            ),
            model=spec.model if spec.model != "mock" else "",
            temperature=spec.temperature,
        )
    else:
        raise ValueError(f"未知 provider: {spec.kind}")
    return SpeechOnlyProvider(provider) if speech_only else provider
