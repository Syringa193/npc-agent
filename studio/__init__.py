"""独立 NPC Studio：项目编辑、策略选择、模拟运行与事件追踪。"""

__version__ = "0.98.0"

from studio.project import StudioProject, load_project, save_project
from studio.engine import StudioRuntime, open_runtime

__all__ = [
    "StudioProject",
    "StudioRuntime",
    "load_project",
    "open_runtime",
    "save_project",
]
