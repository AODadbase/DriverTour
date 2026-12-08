"""事后审计：用真实轨迹检验调度结果（验收标准 A1 / A3 / A5）。

- find_overruns：用 GPX 插值出车辆**实际**经过每个地标的时刻，与讲解结束时刻比较；
- max_airtime_ratio / min_quiet_gap_s：任意滚动窗口内的讲话占比、相邻讲解的安静间隔；
- unaccounted：每个入队的候选是否恰好以 admitted 或 dropped_expired 离开一次。
"""

from collections import Counter
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from app.agents.state import Landmark
from app.geo.bearing import angle_diff, bearing
from app.harness.models import ReasonCode, ScheduleDecision, Utterance
from app.models.schemas import GPSPoint, Track
from app.services.geo import haversine_m
from app.services.replayer import iter_replay

PASSING_M = 20.0  # 与 Scout 一致：小于该距离视为正在经过

Timeline = List[Tuple[float, GPSPoint]]


def track_timeline(track: Track) -> Timeline:
    """(行驶秒数, 位置) 序列。"""
    return [(rp.offset_s, rp.point) for rp in iter_replay(track, speed=1.0)]


def _segment_at(timeline: Timeline, t: float) -> Tuple[GPSPoint, GPSPoint, float]:
    """返回包含 t 的线段 (起点, 终点, 插值比例)。"""
    for (t0, p0), (t1, p1) in zip(timeline, timeline[1:]):
        if t0 <= t <= t1 and t1 > t0:
            return p0, p1, (t - t0) / (t1 - t0)
    _, last = timeline[-1]
    return last, last, 0.0


def actual_pass_time(timeline: Timeline, lm: Landmark, start_t: float, step_s: float = 0.5) -> Optional[float]:
    """从 start_t 起，车辆第一次"经过"地标的时刻：地标落到当前行驶方向的后方，或距离 < PASSING_M。
    轨迹结束前都没经过则返回 None。"""
    target = GPSPoint(lat=lm.lat, lng=lm.lng)
    t, end = start_t, timeline[-1][0]
    while t <= end:
        p0, p1, f = _segment_at(timeline, t)
        pos = GPSPoint(lat=p0.lat + f * (p1.lat - p0.lat), lng=p0.lng + f * (p1.lng - p0.lng))
        dist = haversine_m(pos.lat, pos.lng, lm.lat, lm.lng)
        if dist < PASSING_M:
            return t
        if haversine_m(p0.lat, p0.lng, p1.lat, p1.lng) > 1.0:
            if abs(angle_diff(bearing(p0, p1), bearing(pos, target))) >= 90.0:
                return t
        t += step_s
    return None


def find_overruns(utterances: Iterable[Utterance], landmarks: Dict[str, Landmark], timeline: Timeline) -> List[dict]:
    out = []
    for u in utterances:
        passed_at = actual_pass_time(timeline, landmarks[u.candidate_id], u.start)
        if passed_at is not None and u.end > passed_at:
            out.append({"landmark_id": u.candidate_id, "name": u.name, "end": round(u.end, 1),
                        "passed_at": round(passed_at, 1)})
    return out


def max_airtime_ratio(utterances: Sequence[Utterance], window_s: float) -> float:
    """所有长度为 window_s 的滑动窗口中，讲话占比的最大值。

    占用量是窗口终点 T 的分段线性函数，最大值只可能出现在 T = 某段的 end 或 T - W = 某段的 start。
    """
    if not utterances:
        return 0.0
    ends = [u.end for u in utterances] + [u.start + window_s for u in utterances]

    def used(a: float, b: float) -> float:
        return sum(max(0.0, min(u.end, b) - max(u.start, a)) for u in utterances)

    return round(max(used(T - window_s, T) for T in ends) / window_s, 4)


def min_quiet_gap_s(utterances: Sequence[Utterance]) -> Optional[float]:
    gaps = [b.start - a.end for a, b in zip(utterances, utterances[1:])]
    return round(min(gaps), 2) if gaps else None


def unaccounted(entered_ids: Iterable[str], decisions: Iterable[ScheduleDecision]) -> List[str]:
    """入过队但没有恰好一次 admitted / dropped_expired 的候选 id。"""
    exits = Counter(d.candidate_id for d in decisions
                    if d.reason in (ReasonCode.ADMITTED, ReasonCode.DROPPED_EXPIRED))
    return sorted(cid for cid in set(entered_ids) if exits[cid] != 1)


def summarize(
    utterances: Sequence[Utterance],
    decisions: Sequence[ScheduleDecision],
    entered_ids: Iterable[str],
    landmarks: Dict[str, Landmark],
    timeline: Timeline,
    airtime_window_s: float,
) -> dict:
    counts = Counter(d.reason.value for d in decisions)
    tiers = Counter(d.tier.value for d in decisions if d.reason is ReasonCode.SPOKEN and d.tier)
    degraded = Counter(d.tier.value for d in decisions if d.reason is ReasonCode.DEGRADED_TO_TIER and d.tier)
    return {
        "overruns": find_overruns(utterances, landmarks, timeline),
        "max_airtime_ratio": max_airtime_ratio(utterances, airtime_window_s),
        "min_quiet_gap_s": min_quiet_gap_s(utterances),
        "unaccounted": unaccounted(entered_ids, decisions),
        "utterances": len(utterances),
        "spoken_by_tier": dict(tiers),
        "degraded_to": dict(degraded),
        "counts": dict(sorted(counts.items())),
    }
