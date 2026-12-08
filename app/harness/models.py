"""调度器（harness）的数据模型。字段与 docs/week-3-design.md 第 4.4 节逐一对应，改动时两边同步。"""

from enum import Enum
from typing import Optional

from pydantic import BaseModel

from app.agents.state import Landmark


class NarrationTier(str, Enum):
    FULL = "full"  # 15–20 s
    HIGHLIGHT = "highlight"  # 5–7 s
    SILENCE = "silence"  # 刻意不讲


class ReasonCode(str, Enum):
    ADMITTED = "admitted"
    DEFERRED = "deferred"
    DROPPED_EXPIRED = "dropped_expired"
    SUPPRESSED_COOLDOWN = "suppressed_cooldown"
    SUPPRESSED_AIRTIME = "suppressed_airtime"
    DEGRADED_TO_TIER = "degraded_to_tier"
    SPOKEN = "spoken"
    RELEASED = "released"
    CANCELLED_DEADLINE = "cancelled_deadline"
    CANCELLED_OVERRUN = "cancelled_overrun"


class HarnessConfig(BaseModel):
    prep_budget_s: float = 8.0  # 检索 + 写稿 + 核验的总预算（模拟秒 = 墙钟秒）
    safety_margin_s: float = 2.0  # 讲完到经过之间的余量
    quiet_gap_s: float = 10.0  # 两段讲解之间的最短安静时间
    airtime_window_s: float = 120.0  # 滚动窗口
    airtime_cap: float = 0.6  # 窗口内讲话占比上限
    defer_ttl_s: float = 30.0  # 候选在队列里最多等待多久
    max_horizon_s: float = 60.0  # 经过时间上限（停车时使用）
    full_min_s: float = 15.0
    full_max_s: float = 20.0
    highlight_min_s: float = 5.0
    highlight_max_s: float = 7.0


class Candidate(BaseModel):
    landmark: Landmark
    rank: int  # Scout 给出的名次，从 1 开始
    priority: float
    distance_m: float
    bearing_deg: float
    along_track_m: float
    time_to_pass_s: float
    proposed_at: float  # 行驶时间（秒）

    @property
    def id(self) -> str:
        return self.landmark.id


class ScheduleDecision(BaseModel):
    t: float
    candidate_id: str
    name: str
    action: str  # admit / defer / suppress / degrade / drop / speak / release / cancel
    reason: ReasonCode
    tier: Optional[NarrationTier] = None
    detail: Optional[str] = None
    time_to_pass_s: Optional[float] = None
    window_s: Optional[float] = None
    airtime_s: Optional[float] = None
    budget_s: Optional[float] = None


class Admission(BaseModel):
    candidate: Candidate
    tier: NarrationTier
    budget_s: float
    admitted_at: float
    speak_at: float
    must_end_by: float


class Utterance(BaseModel):
    candidate_id: str
    name: str
    tier: NarrationTier
    start: float
    end: float
    must_end_by: float
