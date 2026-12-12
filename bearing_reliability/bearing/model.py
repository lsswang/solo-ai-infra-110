"""领域模型与常量。

台账事件（Event）描述单台主轴承一次上报：
  - bearing_id : 单台轴承编码
  - version    : 复检更正版次（越大越新）
  - farm       : 所属风场
  - turbine    : 机型
  - hours      : 截至运行小时数
  - state      : 处置状态（在役运转 / 疲劳剥落 / 主动换新）

同一轴承的重复上报与低版次旧件在归并阶段被消解，只保留最高版次的
真实状态（LatestBearing）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional


class State(str, Enum):
    """处置状态。"""

    RUNNING = "running"        # 在役运转（右删失，尚未观察到退服）
    FATIGUE = "fatigue"        # 疲劳剥落（关注事件 / 失效）
    REPLACED = "replaced"      # 主动换新（竞争事件，挤占在险机群）


# 评估窗口：两万五千小时
HORIZON_25K = 25_000

# 采购签发红线：25,000h 疲劳失效率 14%
WARNING_RATE = 0.14

# 专项预算最低门槛：200 万元
MIN_BUDGET_WAN = 200.0


@dataclass(frozen=True, slots=True)
class GroupKey:
    """风场 × 机型 批次键。"""

    farm: str
    turbine: str

    def __str__(self) -> str:  # pragma: no cover - 仅调试用
        return f"{self.farm}|{self.turbine}"


@dataclass(frozen=True, slots=True)
class Event:
    """一条上报事件（可能是重传或旧版次）。"""

    bearing_id: str
    version: int
    farm: str
    turbine: str
    hours: int
    state: State


@dataclass(frozen=True, slots=True)
class LatestBearing:
    """每台轴承最高版次归并后的真实状态。"""

    bearing_id: str
    group: GroupKey
    hours: int
    state: State
    version: int


@dataclass(frozen=True, slots=True)
class CurvePoint:
    """某一事件小时节点上的三项累计比例。"""

    hours: int
    fatigue: float
    replaced: float
    running: float


@dataclass(frozen=True, slots=True)
class GroupSnapshot:
    """某风场机型批次的核验结果（与数据版号绑定）。"""

    group: GroupKey
    version: str
    n_bearings: int
    fatigue_rate_25k: float
    replaced_rate_25k: float
    running_rate_25k: float
    curve: tuple[CurvePoint, ...]
    is_degenerate: bool          # 无在役退出也无主动换新的朴素批次
    naive_failure_fraction: float
