"""两条可互换的归并引擎，实现同一接口。

路径 A —— BucketEngine（常驻小时分桶统计表）
  每台风场机型维护 {(运行小时, 状态): 台数} 分桶表。单条修订命中时只
  触碰至多两处桶计数（旧桶 -1、新桶 +1），随后短程前推即完成在险集更新，
  单笔刷新快至数微秒；代价是额外的桶索引内存。

路径 B —— LatestStateEngine（紧凑最新态）
  只紧凑留存每台轴承的最高版次状态，不维护任何增量统计；查询某批次时
  临时扫出该风场切片重新归桶核算。数据结构极简、免维护增量状态、内存
  最省；单次核算耗时随单风场机组数线性上升。

两者共用 estimator.build_curve 这一套数学实现，输出逐位一致。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections import defaultdict

from .estimator import Curve, build_curve
from .model import Event, GroupKey, LatestBearing, State


def _key(farm: str, turbine: str) -> GroupKey:
    return GroupKey(farm, turbine)


class BaseEngine(ABC):
    """归并引擎公共接口：upsert 消解重传/旧版次，groups 枚举批次。"""

    def __init__(self) -> None:
        # 轴承编码 -> 最高版次状态（两条路径都必须保留，供修订与版号核算）
        self._latest: dict[str, LatestBearing] = {}
        self._intern: dict[tuple[str, str], GroupKey] = {}

    def _group(self, farm: str, turbine: str) -> GroupKey:
        gk = self._intern.get((farm, turbine))
        if gk is None:
            gk = _key(farm, turbine)
            self._intern[(farm, turbine)] = gk
        return gk

    def upsert(self, event: Event) -> bool:
        """灌入一条事件；重复/低版次返回 False（被消解），真实更新返回 True。"""
        latest = self._latest
        bid = event.bearing_id
        cur = latest.get(bid)
        if cur is not None:
            # 最常见的两种噪声先短路：完全相同重传、低版次旧件
            if event.version == cur.version:
                if (
                    cur.hours == event.hours
                    and cur.state is event.state
                    and cur.group.farm == event.farm
                    and cur.group.turbine == event.turbine
                ):
                    return False
            elif event.version < cur.version:
                return False
        gk = self._group(event.farm, event.turbine)
        new = LatestBearing(
            bearing_id=bid,
            group=gk,
            hours=event.hours,
            state=event.state,
            version=event.version,
        )
        self._apply(cur, new)
        latest[bid] = new
        return True

    @abstractmethod
    def _apply(self, old: LatestBearing | None, new: LatestBearing) -> None:
        """子类各自的增量维护钩子。"""

    def latest(self, bearing_id: str) -> LatestBearing | None:
        return self._latest.get(bearing_id)

    def all_latest(self) -> list[LatestBearing]:
        return list(self._latest.values())

    @abstractmethod
    def groups(self) -> list[GroupKey]: ...

    @abstractmethod
    def group_records(self, group: GroupKey) -> list[tuple[int, State]]: ...

    def curve(self, group: GroupKey) -> Curve:
        return build_curve(self.group_records(group))


class BucketEngine(BaseEngine):
    """路径 A：常驻 (小时, 状态) 分桶统计表。"""

    def __init__(self) -> None:
        super().__init__()
        # group -> {(hours, state): count}
        self._buckets: dict[GroupKey, dict[tuple[int, State], int]] = defaultdict(dict)
        # 测试/运维探针：记录每次 upsert 实际改写的桶单元数（期望 <= 2）
        self.cell_mutations = 0

    def _bump(self, group: GroupKey, hours: int, state: State, delta: int) -> None:
        table = self._buckets[group]
        cell = (hours, state)
        val = table.get(cell, 0) + delta
        if val:
            table[cell] = val
        else:
            table.pop(cell, None)  # 归零即删，保持表紧凑
            if not table:
                self._buckets.pop(group, None)  # 整组搬空则注销分组
        self.cell_mutations += 1

    def _apply(self, old: LatestBearing | None, new: LatestBearing) -> None:
        if old is not None:
            if old.group == new.group and old.hours == new.hours and old.state == new.state:
                return
            # 旧桶移出（第一处桶改写）
            self._bump(old.group, old.hours, old.state, -1)
        # 新桶移入（第二处桶改写）—— 单条修订至多两处
        self._bump(new.group, new.hours, new.state, 1)

    def groups(self) -> list[GroupKey]:
        return sorted(self._buckets, key=lambda g: (g.farm, g.turbine))

    def group_records(self, group: GroupKey) -> list[tuple[int, State]]:
        table = self._buckets.get(group)
        if not table:
            return []
        out: list[tuple[int, State]] = []
        for (hours, state), count in table.items():
            out.extend([(hours, state)] * count)
        return out

    def bucket_count(self, group: GroupKey) -> int:
        """该批次当前占用的桶单元数（用于评估桶索引内存开销）。"""
        return len(self._buckets.get(group, ()))


class LatestStateEngine(BaseEngine):
    """路径 B：只留每台轴承最新态，查询时临时归桶。

    仅额外维护 group -> 成员编码集合 的成员索引（不含任何统计量），
    使核算时只扫所属风场切片，复杂度随单风场机组数而非全量台数上升。
    """

    def __init__(self) -> None:
        super().__init__()
        self._members: dict[GroupKey, set[str]] = defaultdict(set)

    def _apply(self, old: LatestBearing | None, new: LatestBearing) -> None:
        # 无任何增量统计需要维护，这正是该路径"免维护增量状态"的含义；
        # 只维护成员索引，把核算范围限定在所属风场切片。
        if old is not None and old.group != new.group:
            self._members[old.group].discard(old.bearing_id)
            if not self._members[old.group]:
                self._members.pop(old.group, None)
        self._members[new.group].add(new.bearing_id)

    def groups(self) -> list[GroupKey]:
        return sorted(self._members, key=lambda g: (g.farm, g.turbine))

    def group_records(self, group: GroupKey) -> list[tuple[int, State]]:
        ids = self._members.get(group)
        if not ids:
            return []
        latest = self._latest
        return [(latest[i].hours, latest[i].state) for i in ids]
