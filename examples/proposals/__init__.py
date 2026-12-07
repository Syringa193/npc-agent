"""外置 proposal tools 示例：只读工具产出提议，最终提交门统一落账。"""

from .buffer import ProposalBuffer
from .install import install_proposals
from .plugin import ProposalHost, ProposalPlugin
from .tool import ProposalBuilder, ProposalTool, make_role_update_tool

__all__ = [
    "ProposalBuffer",
    "ProposalBuilder",
    "ProposalHost",
    "ProposalPlugin",
    "ProposalTool",
    "install_proposals",
    "make_role_update_tool",
]
