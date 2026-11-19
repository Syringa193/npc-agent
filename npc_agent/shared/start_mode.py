"""角色启动模式：游戏对"此刻能不能启动这个角色的 agent"的授权。

模式不是触发器：FORCED 只表示来触发时跳过策略判断，不会自己制造一个回合。
"""

from enum import Enum


class StartMode(Enum):
    OFF = "off"        # 不启动回合，只记录信息
    AUTO = "auto"      # 图/种子可激活；输入层闸门 + 可选激活策略插件
    FORCED = "forced"  # 跳过判断，有触发就启动


def parse_start_mode(
    value: object, default: StartMode = StartMode.AUTO
) -> StartMode:
    """解析 content 里的模式字符串；非法值回退到默认值，避免配置错误放大。"""
    if isinstance(value, StartMode):
        return value
    if isinstance(value, str):
        try:
            return StartMode(value.strip().lower())
        except ValueError:
            return default
    return default
