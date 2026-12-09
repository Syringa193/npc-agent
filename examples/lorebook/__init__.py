"""外部 lorebook 示例：记录、同步、BM25 检索、上下文注入与 recall 工具。

这是可在宿主/会话装配期安装的插件实现，不进入框架核心；默认 BM25，秘密和
audience 过滤仍由 contributor/recall 工具在渲染时执行。
"""

from .contributor import MemoryContributor
from .index import BM25Index, LorebookIndex, tokenize
from .install import install
from .plugin import LorebookHost, LorebookPlugin, install_lorebook
from .records import MemoryRecord, SecretRecord
from .retrieval import summarize_records
from .service import MemoryService
from .store import MemoryStore
from .tavern import TavernImport, import_character_card
from .tool import RecallTool
from .world_info import (
    WorldInfoBook,
    WorldInfoContributor,
    WorldInfoEntry,
    WorldInfoState,
    install_world_info,
)

__all__ = [
    "BM25Index",
    "LorebookHost",
    "LorebookIndex",
    "LorebookPlugin",
    "MemoryContributor",
    "MemoryRecord",
    "MemoryService",
    "MemoryStore",
    "RecallTool",
    "SecretRecord",
    "TavernImport",
    "WorldInfoBook",
    "WorldInfoContributor",
    "WorldInfoEntry",
    "WorldInfoState",
    "import_character_card",
    "install",
    "install_lorebook",
    "install_world_info",
    "summarize_records",
    "tokenize",
]
