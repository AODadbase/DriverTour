"""讲解调度器：准入控制、降级阶梯、单通道仲裁 + 带 TTL 的延迟队列、airtime 与冷却。

纯确定性代码：时钟（行驶秒数 now）由调用方传入，不联网、不调用 LLM。每个公开方法返回本次产生的
ScheduleDecision 列表，由调用方写日志。规则见 docs/week-3-design.md 第 4.3 节。

不变量：每个进入队列的候选，恰好以 admitted 或 dropped_expired 离开一次，之后永不重新入队。
"""

import math
from typing import Dict, Iterable, List, Optional, Set, Tuple

from app.harness.models import (
    Admission,
    Candidate,
    HarnessConfig,
    NarrationTier,
    ReasonCode,
    ScheduleDecision,
    Utterance,
)


class _Entry:
    __slots__ = ("candidate", "enqueued_at")

    def __init__(self, candidate: Candidate, enqueued_at: float):
        self.candidate = candidate
        self.enqueued_at = enqueued_at


def choose_tier(window_s: float, airtime_s: float, cfg: HarnessConfig) -> Tuple[NarrationTier, float, Optional[str]]:
    """降级阶梯。返回 (档位, 时长预算, 降级原因 window|airtime|None)。"""
    avail = min(window_s, airtime_s)
    if avail >= cfg.full_min_s:
        return NarrationTier.FULL, min(avail, cfg.full_max_s), None
    cause = "window" if window_s < cfg.full_min_s else "airtime"
    if avail >= cfg.highlight_min_s:
        return NarrationTier.HIGHLIGHT, min(avail, cfg.highlight_max_s), cause
    cause = "window" if window_s < cfg.highlight_min_s else "airtime"
    return NarrationTier.SILENCE, 0.0, cause


def arbitration_key(c: Candidate) -> Tuple[float, float, str]:
    """优先级高的先讲；同分时先讲更快经过的；最后按 id 保证完全确定。"""
    return (-c.priority, c.time_to_pass_s, c.id)


class NarrationScheduler:
    def __init__(self, cfg: Optional[HarnessConfig] = None):
        self.cfg = cfg or HarnessConfig()
        self.queue: Dict[str, _Entry] = {}
        self.closed_ids: Set[str] = set()
        self.reserved: Optional[Admission] = None  # 已准入、尚未开讲或尚未出结果
        self.utterances: List[Utterance] = []
        self.entered_ids: List[str] = []  # 审计用：所有入过队的 id（按入队顺序）
        self._last_state: Dict[str, Tuple[ReasonCode, Optional[NarrationTier], Optional[str]]] = {}

    # ------------------------------------------------------------------ 查询

    @property
    def last_end(self) -> Optional[float]:
        return self.utterances[-1].end if self.utterances else None

    def busy(self, now: float) -> bool:
        return self.reserved is not None or (self.last_end is not None and now < self.last_end)

    def cooling(self, now: float) -> bool:
        return self.last_end is not None and now < self.last_end + self.cfg.quiet_gap_s

    def airtime_used(self, start: float, end: float) -> float:
        """[start, end] 内已安排的讲话秒数。"""
        return sum(max(0.0, min(u.end, end) - max(u.start, start)) for u in self.utterances)

    def airtime_available(self, speak_at: float) -> float:
        """从 speak_at 开讲时最多还能讲几秒而不让任何滚动窗口超过上限（证明见设计文档 4.3.6）。"""
        w = self.cfg.airtime_window_s
        return max(0.0, self.cfg.airtime_cap * w - self.airtime_used(speak_at - w, speak_at))

    # ------------------------------------------------------------------ 主流程

    def tick(self, now: float, proposals: Iterable[Candidate]) -> Tuple[List[ScheduleDecision], Optional[Admission]]:
        """每个 GPS ping 调用一次。最多准入一个候选。"""
        out: List[ScheduleDecision] = []
        proposed = {c.id: c for c in proposals}

        # ① 合并：已出队的永不重新入队；已有的刷新距离 / 经过时间
        for cid, c in proposed.items():
            if cid in self.closed_ids or (self.reserved and self.reserved.candidate.id == cid):
                continue
            if cid in self.queue:
                self.queue[cid].candidate = c
            else:
                self.queue[cid] = _Entry(c, now)
                self.entered_ids.append(cid)

        # ② 清理过期：不再被提议（已经过 / 转出前方）或 TTL 到期
        for cid in sorted(self.queue):
            entry = self.queue[cid]
            if cid not in proposed:
                out.append(self._drop(now, entry, "passed"))
            elif now - entry.enqueued_at > self.cfg.defer_ttl_s:
                out.append(self._drop(now, entry, "ttl"))

        ordered = sorted((e.candidate for e in self.queue.values()), key=arbitration_key)
        if not ordered:
            return out, None

        # ③ 通道忙 ④ 冷却中
        if self.busy(now):
            out += self._mark_all(now, ordered, "defer", ReasonCode.DEFERRED, detail="channel_busy")
            return out, None
        if self.cooling(now):
            out += self._mark_all(now, ordered, "suppress", ReasonCode.SUPPRESSED_COOLDOWN)
            return out, None

        # ⑤ 仲裁：按优先级逐个做准入
        speak_at = now + self.cfg.prep_budget_s
        airtime = self.airtime_available(speak_at)
        for i, c in enumerate(ordered):
            window = c.time_to_pass_s - self.cfg.prep_budget_s - self.cfg.safety_margin_s
            tier, budget, cause = choose_tier(window, airtime, self.cfg)
            nums = dict(time_to_pass_s=round(c.time_to_pass_s, 1), window_s=round(window, 1),
                        airtime_s=round(airtime, 1))

            if tier is NarrationTier.SILENCE:
                if cause == "window":
                    d = self._mark(now, c, "degrade", ReasonCode.DEGRADED_TO_TIER, tier, detail="window", **nums)
                else:
                    d = self._mark(now, c, "suppress", ReasonCode.SUPPRESSED_AIRTIME, detail="airtime", **nums)
                out += d
                continue

            budget = math.floor(budget * 10) / 10  # 向下取整，保证 speak_at + budget <= must_end_by
            if tier is NarrationTier.HIGHLIGHT:
                out.append(self._decision(now, c, "degrade", ReasonCode.DEGRADED_TO_TIER, tier,
                                          detail=cause, budget_s=budget, **nums))
            admission = Admission(
                candidate=c, tier=tier, budget_s=budget, admitted_at=now, speak_at=speak_at,
                must_end_by=now + c.time_to_pass_s - self.cfg.safety_margin_s,
            )
            out.append(self._decision(now, c, "admit", ReasonCode.ADMITTED, tier, budget_s=budget, **nums))
            self._close(c.id)
            self.reserved = admission
            out += self._mark_all(now, ordered[i + 1:], "defer", ReasonCode.DEFERRED, detail="lower_priority")
            return out, admission

        return out, None

    def start(self, admission: Admission, est_seconds: float) -> List[ScheduleDecision]:
        """讲解稿已就绪：占用通道 [speak_at, speak_at + est_seconds]。超预算则取消（第二道防线）。"""
        self._check_reserved(admission)
        self.reserved = None
        c = admission.candidate
        end = admission.speak_at + est_seconds
        if est_seconds > admission.budget_s + 1e-9 or end > admission.must_end_by + 1e-9:
            return [self._decision(admission.speak_at, c, "cancel", ReasonCode.CANCELLED_OVERRUN, admission.tier,
                                   detail=f"est={est_seconds}s budget={admission.budget_s}s",
                                   budget_s=admission.budget_s)]
        self.utterances.append(Utterance(candidate_id=c.id, name=c.landmark.name, tier=admission.tier,
                                         start=admission.speak_at, end=end, must_end_by=admission.must_end_by))
        return [self._decision(admission.speak_at, c, "speak", ReasonCode.SPOKEN, admission.tier,
                               detail=f"{admission.speak_at:.1f}-{end:.1f}", budget_s=admission.budget_s)]

    def release(self, admission: Admission, now: float, reason: ReasonCode = ReasonCode.RELEASED,
                detail: Optional[str] = None) -> List[ScheduleDecision]:
        """没讲成（no_source / failed_check / 超时）：立即释放通道，不计 airtime。"""
        self._check_reserved(admission)
        self.reserved = None
        action = "cancel" if reason in (ReasonCode.CANCELLED_DEADLINE, ReasonCode.CANCELLED_OVERRUN) else "release"
        return [self._decision(now, admission.candidate, action, reason, admission.tier, detail=detail,
                               budget_s=admission.budget_s)]

    def finish(self, now: float) -> List[ScheduleDecision]:
        """行程结束：队列里剩下的全部以 dropped_expired(end_of_track) 出队。"""
        return [self._drop(now, self.queue[cid], "end_of_track") for cid in sorted(self.queue)]

    # ------------------------------------------------------------------ 内部

    def _check_reserved(self, admission: Admission) -> None:
        if self.reserved is None or self.reserved.candidate.id != admission.candidate.id:
            raise ValueError("admission is not the reserved one")

    def _close(self, cid: str) -> None:
        self.queue.pop(cid, None)
        self.closed_ids.add(cid)
        self._last_state.pop(cid, None)

    def _drop(self, now: float, entry: _Entry, cause: str) -> ScheduleDecision:
        c = entry.candidate
        self._close(c.id)
        return self._decision(now, c, "drop", ReasonCode.DROPPED_EXPIRED, detail=cause,
                              time_to_pass_s=round(c.time_to_pass_s, 1))

    def _mark(self, now: float, c: Candidate, action: str, reason: ReasonCode,
              tier: Optional[NarrationTier] = None, detail: Optional[str] = None, **nums) -> List[ScheduleDecision]:
        """状态类决策：同一候选的 (reason, tier, detail) 没变时不重复输出。"""
        key = (reason, tier, detail)
        if self._last_state.get(c.id) == key:
            return []
        self._last_state[c.id] = key
        return [self._decision(now, c, action, reason, tier, detail=detail, **nums)]

    def _mark_all(self, now: float, cands: Iterable[Candidate], action: str, reason: ReasonCode,
                  detail: Optional[str] = None) -> List[ScheduleDecision]:
        out: List[ScheduleDecision] = []
        for c in cands:
            out += self._mark(now, c, action, reason, detail=detail, time_to_pass_s=round(c.time_to_pass_s, 1))
        return out

    @staticmethod
    def _decision(now: float, c: Candidate, action: str, reason: ReasonCode,
                  tier: Optional[NarrationTier] = None, **kw) -> ScheduleDecision:
        return ScheduleDecision(t=now, candidate_id=c.id, name=c.landmark.name, action=action, reason=reason,
                                tier=tier, **kw)
