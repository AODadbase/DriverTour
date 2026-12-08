"""Scout：候选生成器。

Week 3 起，Scout 只负责"发现 + 排序"：propose_candidates 返回所有在前方、在范围内、尚未结束的地标，
按优先级排好序，附带经过时间。讲不讲、讲哪个、讲多长由 app/harness/scheduler.py 决定。

select_landmark 保留 Week 2 的行为（只选最近的一个，含 too_close 判断），供 Week 2 的图与测试使用。
纯计算，不联网、不调用 LLM。
"""

from typing import Any, Dict, List, Optional

from app.agents.decision_log import DecisionLog
from app.agents.state import Landmark, TourState
from app.geo.bearing import MIN_HEADING_SPEED_MPS, angle_diff, bearing, is_ahead
from app.harness.deadline import along_track_m, time_to_pass_s
from app.harness.models import Candidate, HarnessConfig
from app.models.schemas import GPSPoint
from app.services.geo import haversine_m

MAX_RANGE_M = 600.0  # 超过该距离暂不考虑
PASSING_M = 20.0  # 小于该距离视为正在经过，方位角已无意义
CONE_DEG = 60.0  # 前方扇形的单侧半角
MIN_WINDOW_S = 8.0  # 来不及讲完一句话
MAX_WINDOW_S = 45.0  # 单段讲解时长上限
SPEECH_WPS = 2.5  # 英文语速：词 / 秒


def arrival_window_s(distance_m: float, speed_mps: float) -> float:
    """按当前车速到达地标所需秒数，上限 MAX_WINDOW_S；低速时直接取上限。"""
    if speed_mps < MIN_HEADING_SPEED_MPS:
        return MAX_WINDOW_S
    return min(distance_m / speed_mps, MAX_WINDOW_S)


def distance_to(position: GPSPoint, lm: Landmark) -> float:
    return haversine_m(position.lat, position.lng, lm.lat, lm.lng)


def _geometry_reject_reason(state: TourState, lm: Landmark, dist: float) -> Optional[str]:
    """Week 3 候选过滤：只看几何与历史，不看时间窗口（时间交给调度器做准入 / 降级）。"""
    if lm.id in state.narrated_ids:
        return "already_narrated"
    if lm.id in state.skipped_ids:
        return "already_skipped"
    if dist > MAX_RANGE_M:
        return "out_of_range"
    if state.heading is None or dist < PASSING_M:
        return "behind"
    if not is_ahead(state.heading, bearing(state.position, GPSPoint(lat=lm.lat, lng=lm.lng)), CONE_DEG):
        return "behind"
    return None


def _reject_reason(state: TourState, lm: Landmark, dist: float) -> Optional[str]:
    reason = _geometry_reject_reason(state, lm, dist)
    if reason is None and arrival_window_s(dist, state.speed_mps) < MIN_WINDOW_S:
        return "too_close"
    return reason


def select_landmark(state: TourState, log: Optional[DecisionLog] = None) -> Optional[Landmark]:
    """按设计文档 6.2 的规则过滤，返回距离最近的合格地标；拒绝原因按变化写日志。"""
    best: Optional[Landmark] = None
    best_dist = float("inf")

    for lm in state.candidates:
        dist = distance_to(state.position, lm)
        reason = _reject_reason(state, lm, dist)
        if reason is None:
            if dist < best_dist:
                best, best_dist = lm, dist
            continue
        if log:
            log.log_on_change(
                "scout", "reject", reason, lm.id, landmark=lm.name, **_geo_detail(state, lm, dist)
            )
    return best


def _geo_detail(state: TourState, lm: Landmark, dist: float) -> Dict[str, Any]:
    b = bearing(state.position, GPSPoint(lat=lm.lat, lng=lm.lng))
    return {
        "distance_m": round(dist, 1),
        "bearing": round(b, 1),
        "heading": None if state.heading is None else round(state.heading, 1),
    }


def make_scout_node(log: DecisionLog):
    async def scout(state: TourState) -> Dict[str, Any]:
        selected = select_landmark(state, log)
        if selected is None:
            log.log("scout", "none", "nothing_selected", candidates=len(state.candidates))
            return {"selected": None}

        dist = distance_to(state.position, selected)
        log.log(
            "scout",
            "select",
            "selected",
            landmark_id=selected.id,
            landmark=selected.name,
            window_s=round(arrival_window_s(dist, state.speed_mps), 1),
            speed_mps=round(state.speed_mps, 1),
            **_geo_detail(state, selected, dist),
        )
        return {"selected": selected}

    return scout


# ---------------------------------------------------------------- Week 3：候选生成

CATEGORY_WEIGHTS = {
    "museum": 1.0,
    "historic_site": 0.9,
    "monument": 0.9,
    "theatre": 0.8,
    "university": 0.7,
    "place_of_worship": 0.6,
    "park": 0.5,
}
DEFAULT_CATEGORY_WEIGHT = 0.4


def category_weight(category: Optional[str]) -> float:
    return CATEGORY_WEIGHTS.get((category or "").lower(), DEFAULT_CATEGORY_WEIGHT)


def priority_score(category: Optional[str], distance_m: float, off_axis_deg: float) -> float:
    """确定性优先级，范围 [0, 1]：类别 60%，距离 25%，是否在正前方 15%。"""
    proximity = max(0.0, 1.0 - distance_m / MAX_RANGE_M)
    centrality = max(0.0, 1.0 - abs(off_axis_deg) / CONE_DEG)
    return round(0.6 * category_weight(category) + 0.25 * proximity + 0.15 * centrality, 4)


def propose_candidates(
    state: TourState, now: float, cfg: Optional[HarnessConfig] = None, log: Optional[DecisionLog] = None
) -> List[Candidate]:
    """返回排好序的候选列表（rank 从 1 开始）。排序键与调度器仲裁一致：优先级降序、经过时间升序、id。"""
    cfg = cfg or HarnessConfig()
    found = []
    for lm in state.candidates:
        dist = distance_to(state.position, lm)
        reason = _geometry_reject_reason(state, lm, dist)
        if reason is not None:
            if log:
                log.log_on_change("scout", "reject", reason, lm.id, landmark=lm.name, **_geo_detail(state, lm, dist))
            continue
        b = bearing(state.position, GPSPoint(lat=lm.lat, lng=lm.lng))
        along = along_track_m(dist, state.heading, b)
        found.append(dict(
            landmark=lm,
            priority=priority_score(lm.category, dist, angle_diff(state.heading, b)),
            distance_m=round(dist, 1),
            bearing_deg=round(b, 1),
            along_track_m=round(along, 1),
            time_to_pass_s=round(time_to_pass_s(along, state.speed_mps, cfg.max_horizon_s), 2),
            proposed_at=now,
        ))
    found.sort(key=lambda f: (-f["priority"], f["time_to_pass_s"], f["landmark"].id))
    return [Candidate(rank=i, **f) for i, f in enumerate(found, start=1)]
