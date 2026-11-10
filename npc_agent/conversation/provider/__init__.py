"""LLM api 适配子块：核心循环只依赖 LLMProvider 协议。"""

from .base import LLMProvider
from .mock import MockProvider

__all__ = ["LLMProvider", "MockProvider"]