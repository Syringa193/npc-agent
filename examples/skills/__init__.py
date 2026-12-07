"""外置技能示例：元数据常驻、正文按需、工具白名单与模板展开。"""

from .catalog import SkillCatalog, SkillMeta, parse_frontmatter
from .contributors import SkillBodyContributor, SkillIndexContributor
from .install import install_skills
from .plugin import SkillHost, SkillPlugin
from .runtime import READ_SKILL_TOOL, SkillActivation, SkillRuntime
from .templates import PromptTemplate, TemplateCatalog, expand_template
from .tool import ReadSkillTool

__all__ = [
    "PromptTemplate",
    "READ_SKILL_TOOL",
    "ReadSkillTool",
    "SkillActivation",
    "SkillBodyContributor",
    "SkillCatalog",
    "SkillHost",
    "SkillIndexContributor",
    "SkillMeta",
    "SkillPlugin",
    "SkillRuntime",
    "TemplateCatalog",
    "expand_template",
    "install_skills",
    "parse_frontmatter",
]
