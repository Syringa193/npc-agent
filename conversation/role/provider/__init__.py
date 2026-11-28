"""LLM provider 适配子域：agent 循环只依赖 LLMProvider 协议。

MockProvider 提供离线规则替身；OpenAICompatProvider 按需导入 SDK；
RetryingProvider 负责分类重试；RoutingProvider 只在单次请求边界选择模型。
判断器等语义组件不属于本子域。
"""

from .mock import MockProvider
from .openai_compat import OpenAICompatProvider
from .retry import RetryingProvider, is_retryable
from .model_routing import RoutingProvider

__all__ = [
    "MockProvider",
    "OpenAICompatProvider",
    "RetryingProvider",
    "RoutingProvider",
    "is_retryable",
]
