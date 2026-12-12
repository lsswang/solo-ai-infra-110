"""备件采购签发台。

输入：核验服务给出的风场机型 25,000h 疲劳失效率 + 数据版号；
     本台自有的年度技改审计冻结锁、风场备件专项预算额度。

裁定优先级（按序短路）：
  1. 失效率未越过 14% 警戒线        -> HOLD   维持安全库存，不签采购；
  2. 审计冻结锁开启                 -> DELAY  审计冻结延后；
  3. 专项预算低于 200 万门槛/不够批 -> DELAY  预算不足延后；
  4. 未冻结且资金充沛               -> APPROVE 批复整批采购并扣减预算。

每张签单落库为不可变记录，冻结当时的失效率、数据版号与全部裁定参数。
历史签单按编码复核只返回只读副本；用旧快照版号与当前数据对照会被明确
标记为快照断链（STALE_SNAPSHOT），严禁据此改单。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from itertools import count

from .model import GroupKey, MIN_BUDGET_WAN, WARNING_RATE
from .service import VerificationService


class Decision(str, Enum):
    APPROVED = "approved"                       # 批复整批采购
    HOLD_SAFETY_STOCK = "hold_safety_stock"     # 维持安全库存
    DELAYED_AUDIT_FROZEN = "delayed_audit"      # 审计冻结延后
    DELAYED_BUDGET = "delayed_budget"           # 预算不足延后


REASON_TEXT = {
    Decision.APPROVED: "失效率越过红线且未冻结、资金充沛，批复整批采购",
    Decision.HOLD_SAFETY_STOCK: "失效率未达14%警戒线，维持安全库存",
    Decision.DELAYED_AUDIT_FROZEN: "年度技改审计冻结锁开启，审计冻结延后",
    Decision.DELAYED_BUDGET: "专项预算低于200万元门槛或不足以批复，预算不足延后",
}


class StaleSnapshotError(RuntimeError):
    """用与当前数据版号不一致的旧快照进行对照时抛出。"""


@dataclass(frozen=True, slots=True)
class OrderRecord:
    """不可变历史签单（含未批准的裁定留痕）。"""

    code: str
    farm: str
    turbine: str
    decision: Decision
    reason: str
    fatigue_rate: float
    warning_line: float
    data_version: str
    amount_wan: float
    budget_after_wan: float
    seq: int


class ProcurementDesk:
    def __init__(
        self,
        verification: VerificationService,
        audit_frozen: dict[str, bool] | None = None,
        budget_wan: dict[str, float] | None = None,
    ) -> None:
        self._svc = verification
        self._frozen: dict[str, bool] = dict(audit_frozen or {})
        self._budget: dict[str, float] = dict(budget_wan or {})
        self._seq = count(1)
        self._ledger: dict[str, OrderRecord] = {}

    # ----- 本台自有管控项（风场级） -----
    def set_audit_freeze(self, farm: str, frozen: bool) -> None:
        self._frozen[farm] = frozen

    def set_budget(self, farm: str, budget_wan: float) -> None:
        self._budget[farm] = budget_wan

    def budget(self, farm: str) -> float:
        return self._budget.get(farm, 0.0)

    def is_audit_frozen(self, farm: str) -> bool:
        return self._frozen.get(farm, False)

    # ----- 裁定 -----
    def adjudicate(
        self, group: GroupKey, request_amount_wan: float
    ) -> OrderRecord:
        farm = group.farm
        rate = self._svc.fatigue_rate_25k(group)
        version = self._svc.data_version()
        seq = next(self._seq)
        code = f"PO-{farm}-{seq:06d}"

        if rate <= WARNING_RATE:
            decision = Decision.HOLD_SAFETY_STOCK
        elif self.is_audit_frozen(farm):
            decision = Decision.DELAYED_AUDIT_FROZEN
        elif self.budget(farm) < MIN_BUDGET_WAN or self.budget(farm) < request_amount_wan:
            decision = Decision.DELAYED_BUDGET
        else:
            decision = Decision.APPROVED

        budget_after = self.budget(farm)
        if decision == Decision.APPROVED:
            budget_after = self.budget(farm) - request_amount_wan
            self._budget[farm] = budget_after

        record = OrderRecord(
            code=code,
            farm=farm,
            turbine=group.turbine,
            decision=decision,
            reason=REASON_TEXT[decision],
            fatigue_rate=rate,
            warning_line=WARNING_RATE,
            data_version=version,
            amount_wan=request_amount_wan,
            budget_after_wan=budget_after,
            seq=seq,
        )
        # 同一编码只允许写入一次，历史裁定永不被覆盖
        assert code not in self._ledger
        self._ledger[code] = record
        return record

    # ----- 只读回查 -----
    def review(self, code: str) -> OrderRecord:
        """按编码复核历史签单：返回的就是落库时的不可变记录。"""
        if code not in self._ledger:
            raise KeyError(code)
        return self._ledger[code]

    def all_orders(self) -> tuple[OrderRecord, ...]:
        return tuple(sorted(self._ledger.values(), key=lambda r: r.seq))

    def cross_check(self, record: OrderRecord) -> bool:
        """用签单冻结的版号与当前数据对照；旧快照断链立即拒绝。"""
        if record.data_version != self._svc.data_version():
            raise StaleSnapshotError(
                f"{record.code} 冻结版号 {record.data_version[:10]}… "
                f"与当前 {self._svc.data_version()[:10]}… 不一致，快照断链"
            )
        return True

    def reconcile(self, record: OrderRecord) -> dict[str, object]:
        """复核历史签单内容是否仍与当前核验口径一致（不改动签单本身）。"""
        current_version = self._svc.data_version()
        stale = record.data_version != current_version
        current_rate = self._svc.fatigue_rate_25k(
            GroupKey(record.farm, record.turbine)
        )
        return {
            "code": record.code,
            "immutable_record": record,
            "stale_snapshot": stale,
            "rate_drift": current_rate - record.fatigue_rate,
            "current_rate": current_rate,
        }
