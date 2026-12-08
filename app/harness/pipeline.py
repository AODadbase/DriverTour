"""主循环：重放事件 → Scout 候选 → 调度器 → 按准入档位讲解（LangGraph 或桩函数）。

调度器只看到"准入了一个候选"以及"最后讲了几秒 / 没讲成"；具体怎么生成讲解由注入的 narrate 决定：
- 真实运行：make_graph_narrator（researcher → writer(tier) ⇄ checker，带截止时间）；
- 离线重放 / 测试：stub_narrator（不联网、不调用 LLM）。
"""

import math
from typing import Awaitable, Callable, Dict, List, Optional, Set

from pydantic import BaseModel

from app.agents.decision_log import DecisionLog
from app.agents.graph import run_graph
from app.agents.scout import SPEECH_WPS, propose_candidates
from app.agents.state import Landmark, Script, TourState
from app.geo.bearing import HeadingTracker
from app.harness.audit import summarize, track_timeline
from app.harness.deadline import Deadline, DeadlineExceeded
from app.harness.models import Admission, HarnessConfig, ReasonCode, ScheduleDecision
from app.harness.scheduler import NarrationScheduler
from app.models.schemas import ReplayPoint, Track
from app.services.replayer import replay


class NarrationOutcome(BaseModel):
    script: Optional[Script] = None
    failure: Optional[str] = None  # no_source / failed_check / deadline_exceeded / …
    facts: List[str] = []
    skipped_ids: List[str] = []


Narrator = Callable[[TourState, Deadline], Awaitable[NarrationOutcome]]
LandmarkSource = Callable[[ReplayPoint], Awaitable[List[Landmark]]]


class PipelineResult(BaseModel):
    narrations: List[dict]
    summary: dict


def log_decisions(log: DecisionLog, decisions: List[ScheduleDecision]) -> None:
    for d in decisions:
        extra = d.model_dump(exclude={"t", "candidate_id", "name", "action", "reason"}, exclude_none=True)
        if "tier" in extra:
            extra["tier"] = d.tier.value
        if log.t_sim is None or abs(d.t - log.t_sim) > 1e-6:
            extra["t_event"] = round(d.t, 1)  # 例如 spoken 的开讲时刻在 now + prep_budget_s
        log.log("scheduler", d.action, d.reason.value, landmark_id=d.candidate_id, landmark=d.name, **extra)


async def run_pipeline(
    track: Track,
    landmarks_for: LandmarkSource,
    narrate: Narrator,
    log: DecisionLog,
    cfg: Optional[HarnessConfig] = None,
    speed: float = 1000.0,
    sleep=None,
    on_narration: Optional[Callable[[dict], None]] = None,
) -> PipelineResult:
    cfg = cfg or HarnessConfig()
    sched = NarrationScheduler(cfg)
    tracker = HeadingTracker()
    decisions: List[ScheduleDecision] = []
    skipped: Set[str] = set()
    seen: Dict[str, Landmark] = {}
    narrations: List[dict] = []

    def emit(ds: List[ScheduleDecision]) -> None:
        decisions.extend(ds)
        log_decisions(log, ds)

    t_drive = 0.0
    kwargs = {"sleep": sleep} if sleep else {}
    async for rp in replay(track, speed=speed, **kwargs):
        t_drive = round(rp.offset_s * speed, 3)  # 还原为真实行驶时间
        log.t_sim = round(t_drive, 1)
        tracker.update(rp.point)

        pool = await landmarks_for(rp)
        for lm in pool:
            seen.setdefault(lm.id, lm)
        state = TourState(
            position=rp.point,
            heading=tracker.heading,
            speed_mps=tracker.speed_mps,
            candidates=pool,
            narrated_ids=sorted(sched.closed_ids),
            skipped_ids=sorted(skipped),
        )
        proposals = propose_candidates(state, t_drive, cfg, log)
        ds, admission = sched.tick(t_drive, proposals)
        emit(ds)
        if admission is None:
            continue

        outcome = await _narrate(narrate, state, admission, cfg)
        skipped.update(outcome.skipped_ids)
        if outcome.script is None:
            reason = ReasonCode.CANCELLED_DEADLINE if outcome.failure == "deadline_exceeded" else ReasonCode.RELEASED
            emit(sched.release(admission, t_drive, reason, detail=outcome.failure))
            continue

        ds = sched.start(admission, outcome.script.est_seconds)
        emit(ds)
        if ds[-1].reason is ReasonCode.SPOKEN:
            u = sched.utterances[-1]
            item = {
                "t_admit": round(t_drive, 1),
                "start": round(u.start, 1),
                "end": round(u.end, 1),
                "must_end_by": round(u.must_end_by, 1),
                "tier": admission.tier.value,
                "landmark": admission.candidate.landmark.name,
                "script": outcome.script.model_dump(),
                "facts": outcome.facts,
            }
            narrations.append(item)
            if on_narration:
                on_narration(item)

    log.t_sim = round(t_drive, 1)
    emit(sched.finish(t_drive))
    summary = summarize(sched.utterances, decisions, sched.entered_ids, seen, track_timeline(track),
                        cfg.airtime_window_s)
    log.log("harness", "summary", "audit", **summary)
    return PipelineResult(narrations=narrations, summary=summary)


async def _narrate(narrate: Narrator, state: TourState, admission: Admission, cfg: HarnessConfig) -> NarrationOutcome:
    nstate = state.model_copy(update={
        "selected": admission.candidate.landmark,
        "tier": admission.tier.value,
        "budget_s": admission.budget_s,
    })
    deadline = Deadline.after(cfg.prep_budget_s)
    try:
        # 节点内部用子截止时间；外层再包一次作为兜底
        return await deadline.run(narrate(nstate, deadline))
    except DeadlineExceeded:
        return NarrationOutcome(failure="deadline_exceeded")


# ---------------------------------------------------------------- narrators

def make_graph_narrator(graph, log: DecisionLog) -> Narrator:
    """真实讲解：LangGraph（从 researcher 开始）。失败原因取该地标在图中最后一条日志的 reason。"""

    async def narrate(state: TourState, deadline: Deadline) -> NarrationOutcome:
        mark = len(log.records)
        final = await run_graph(graph, state, deadline)
        if final.script is not None:
            return NarrationOutcome(script=final.script, facts=final.research.facts, skipped_ids=final.skipped_ids)
        mine = [r for r in log.records[mark:] if r.get("landmark_id") == state.selected.id]
        failure = mine[-1]["reason"] if mine else "unknown"
        return NarrationOutcome(failure=failure, skipped_ids=final.skipped_ids)

    return narrate


TYPICAL_SECONDS = {"full": 18.0, "highlight": 6.0}


def stub_narrator(failures: Optional[Dict[str, str]] = None) -> Narrator:
    """离线桩：不联网、不调用 LLM，按档位生成占位讲解（时长 = min(budget, 典型时长)）。
    failures 可指定某些地标模拟失败（例如 {"id": "no_source"}）。"""
    failures = failures or {}

    async def narrate(state: TourState, deadline: Deadline) -> NarrationOutcome:
        lm = state.selected
        if lm.id in failures:
            return NarrationOutcome(failure=failures[lm.id], skipped_ids=state.skipped_ids + [lm.id])
        seconds = min(state.budget_s, TYPICAL_SECONDS[state.tier])
        words = math.floor(seconds * SPEECH_WPS)
        text = f"[dry-run {state.tier}] narration about {lm.name}"
        script = Script(landmark_id=lm.id, text=text, word_count=words, est_seconds=round(words / SPEECH_WPS, 1),
                        source_url="dry-run://no-source", citations=[], window_s=state.budget_s, tier=state.tier)
        return NarrationOutcome(script=script)

    return narrate
