"""调度器的确定性测试：固定的合成事件序列，零 LLM 调用、零网络。

默认配置下：prep 8 s + margin 2 s，所以 window = time_to_pass - 10。
FULL 需要 window >= 15（time_to_pass >= 25）；HIGHLIGHT 需要 window >= 5（time_to_pass >= 15）。
"""

import pytest

from app.agents.state import Landmark
from app.harness.audit import max_airtime_ratio, min_quiet_gap_s, unaccounted
from app.harness.models import Candidate, HarnessConfig, NarrationTier, ReasonCode
from app.harness.scheduler import NarrationScheduler, choose_tier

FULL, HIGHLIGHT, SILENCE = NarrationTier.FULL, NarrationTier.HIGHLIGHT, NarrationTier.SILENCE
R = ReasonCode


def cand(id_, ttp=40.0, priority=0.5, t=0.0):
    return Candidate(
        landmark=Landmark(id=id_, name=id_.upper(), lat=40.0, lng=-88.0),
        rank=1, priority=priority, distance_m=ttp * 10, bearing_deg=0.0, along_track_m=ttp * 10,
        time_to_pass_s=ttp, proposed_at=t,
    )


def reasons(decisions):
    return [(d.candidate_id, d.reason.value, d.tier.value if d.tier else None) for d in decisions]


def admit_and_speak(s, now, proposals, seconds):
    ds, adm = s.tick(now, proposals)
    assert adm is not None
    return ds + s.start(adm, seconds), adm


# ---------------------------------------------------------------- 降级阶梯


@pytest.mark.parametrize(
    "window, airtime, expected",
    [
        (30, 72, (FULL, 20.0, None)),
        (16, 72, (FULL, 16.0, None)),
        (10, 72, (HIGHLIGHT, 7.0, "window")),
        (6, 72, (HIGHLIGHT, 6.0, "window")),
        (30, 10, (HIGHLIGHT, 7.0, "airtime")),
        (3, 72, (SILENCE, 0.0, "window")),
        (30, 2, (SILENCE, 0.0, "airtime")),
    ],
)
def test_choose_tier(window, airtime, expected):
    assert choose_tier(window, airtime, HarnessConfig()) == expected


# ---------------------------------------------------------------- 准入


def test_admits_full_when_window_is_large():
    s = NarrationScheduler()
    ds, adm = s.tick(0.0, [cand("a", ttp=40)])
    assert reasons(ds) == [("a", "admitted", "full")]
    assert adm.tier is FULL and adm.budget_s == 20.0
    assert adm.speak_at == 8.0 and adm.must_end_by == 38.0


def test_degrades_to_highlight():
    s = NarrationScheduler()
    ds, adm = s.tick(0.0, [cand("a", ttp=18)])  # window 8
    assert reasons(ds) == [("a", "degraded_to_tier", "highlight"), ("a", "admitted", "highlight")]
    assert ds[0].detail == "window"
    assert adm.budget_s == 7.0


def test_degrades_to_silence_stays_queued_then_expires():
    s = NarrationScheduler()
    ds, adm = s.tick(0.0, [cand("a", ttp=12)])  # window 2
    assert adm is None
    assert reasons(ds) == [("a", "degraded_to_tier", "silence")]
    assert "a" in s.queue
    # 同样的状态不重复记日志
    assert s.tick(1.0, [cand("a", ttp=11)])[0] == []
    # 车开过去了 → dropped_expired
    ds, _ = s.tick(2.0, [])
    assert reasons(ds) == [("a", "dropped_expired", None)]
    assert ds[0].detail == "passed"


def test_silence_recovers_when_car_stops():
    s = NarrationScheduler()
    s.tick(0.0, [cand("a", ttp=12)])
    ds, adm = s.tick(1.0, [cand("a", ttp=60)])  # 红灯停车，经过时间取上限
    assert adm is not None and adm.tier is FULL
    assert reasons(ds) == [("a", "admitted", "full")]


# ---------------------------------------------------------------- 仲裁


def test_higher_priority_wins_and_others_deferred():
    s = NarrationScheduler()
    ds, adm = s.tick(0.0, [cand("low", priority=0.3), cand("high", priority=0.9)])
    assert adm.candidate.id == "high"
    assert reasons(ds) == [("high", "admitted", "full"), ("low", "deferred", None)]
    assert ds[1].detail == "lower_priority"


def test_tie_broken_by_time_to_pass_then_id():
    s = NarrationScheduler()
    _, adm = s.tick(0.0, [cand("b", ttp=50), cand("a", ttp=30), cand("c", ttp=30)])
    assert adm.candidate.id == "a"


def test_skips_silenced_top_candidate_and_admits_next():
    s = NarrationScheduler()
    ds, adm = s.tick(0.0, [cand("urgent", ttp=12, priority=0.9), cand("later", ttp=40, priority=0.5)])
    assert adm.candidate.id == "later"
    assert reasons(ds) == [("urgent", "degraded_to_tier", "silence"), ("later", "admitted", "full")]


def test_at_most_one_admission_per_tick():
    s = NarrationScheduler()
    _, adm = s.tick(0.0, [cand("a"), cand("b")])
    assert adm is not None
    ds, adm2 = s.tick(0.0, [cand("b")])
    assert adm2 is None  # 通道已被预留
    assert reasons(ds) == [("b", "deferred", None)]


# ---------------------------------------------------------------- 通道、冷却、airtime


def test_channel_busy_then_cooldown_then_admit():
    s = NarrationScheduler()
    admit_and_speak(s, 0.0, [cand("a", ttp=50)], 18.0)  # 讲 8–26 s
    ds, adm = s.tick(10.0, [cand("b", ttp=50)])
    assert adm is None and reasons(ds) == [("b", "deferred", None)] and ds[0].detail == "channel_busy"
    ds, adm = s.tick(30.0, [cand("b", ttp=45)])  # 26 + 10 = 36 之前都在冷却
    assert adm is None and reasons(ds) == [("b", "suppressed_cooldown", None)]
    ds, adm = s.tick(36.0, [cand("b", ttp=40)])
    assert adm is not None
    assert adm.speak_at - s.last_end >= 10.0


def test_release_frees_channel_without_airtime():
    s = NarrationScheduler()
    _, adm = s.tick(0.0, [cand("a")])
    ds = s.release(adm, 0.0, R.RELEASED, detail="no_source")
    assert reasons(ds) == [("a", "released", "full")]
    assert s.utterances == [] and not s.busy(0.0)
    _, adm2 = s.tick(0.0, [cand("b")])
    assert adm2.candidate.id == "b"


def test_cancelled_deadline_is_logged():
    s = NarrationScheduler()
    _, adm = s.tick(0.0, [cand("a")])
    ds = s.release(adm, 0.0, R.CANCELLED_DEADLINE, detail="deadline_exceeded")
    assert ds[0].action == "cancel" and ds[0].reason is R.CANCELLED_DEADLINE


def test_start_over_budget_is_cancelled():
    s = NarrationScheduler()
    _, adm = s.tick(0.0, [cand("a", ttp=18)])  # budget 7
    ds = s.start(adm, 9.0)
    assert reasons(ds) == [("a", "cancelled_overrun", "highlight")]
    assert s.utterances == []


def test_airtime_cap_degrades_then_suppresses():
    # 窗口 100 s、上限 50% → 50 s；冷却设为 0 方便构造连续讲话
    cfg = HarnessConfig(airtime_window_s=100.0, airtime_cap=0.5, quiet_gap_s=0.0, prep_budget_s=0.0,
                        safety_margin_s=0.0, defer_ttl_s=1000.0)
    s = NarrationScheduler(cfg)
    admit_and_speak(s, 0.0, [cand("a", ttp=60)], 20.0)   # 0–20
    admit_and_speak(s, 20.0, [cand("b", ttp=60)], 20.0)  # 20–40，已用 40 s
    ds, adm = s.tick(40.0, [cand("c", ttp=60)])          # 只剩 10 s → HIGHLIGHT
    assert reasons(ds) == [("c", "degraded_to_tier", "highlight"), ("c", "admitted", "highlight")]
    assert ds[0].detail == "airtime"
    s.start(adm, 7.0)                                     # 40–47，已用 47 s
    ds, adm = s.tick(47.0, [cand("d", ttp=60)])          # 只剩 3 s → 等待
    assert adm is None and reasons(ds) == [("d", "suppressed_airtime", None)]
    ds, adm = s.tick(110.0, [cand("d", ttp=60)])         # [10, 110] 内已用 37 s → 剩 13 s
    assert adm is not None and adm.tier is HIGHLIGHT
    s.start(adm, 7.0)
    assert max_airtime_ratio(s.utterances, 100.0) <= 0.5 + 1e-9


# ---------------------------------------------------------------- 队列生命周期


def test_ttl_expiry():
    s = NarrationScheduler(HarnessConfig(defer_ttl_s=30.0))
    admit_and_speak(s, 0.0, [cand("a", ttp=60)], 20.0)
    s.tick(5.0, [cand("b", ttp=60)])
    ds, _ = s.tick(36.0, [cand("b", ttp=60)])
    assert ("b", "dropped_expired", None) in reasons(ds)
    assert [d.detail for d in ds if d.candidate_id == "b"] == ["ttl"]


def test_closed_candidates_never_requeue():
    s = NarrationScheduler()
    s.tick(0.0, [cand("a", ttp=12)])
    s.tick(1.0, [])  # a 过期
    ds, adm = s.tick(2.0, [cand("a", ttp=40)])
    assert ds == [] and adm is None and "a" not in s.queue


def test_finish_drops_remaining():
    s = NarrationScheduler()
    s.tick(0.0, [cand("a", ttp=12)])
    ds = s.finish(5.0)
    assert reasons(ds) == [("a", "dropped_expired", None)] and ds[0].detail == "end_of_track"


def test_every_candidate_exits_exactly_once():
    s = NarrationScheduler()
    log = []
    for t, props in SEQUENCE:
        ds, adm = s.tick(t, props)
        log += ds
        if adm:
            log += s.start(adm, min(adm.budget_s, 18.0))
    log += s.finish(200.0)
    assert unaccounted(s.entered_ids, log) == []


# ---------------------------------------------------------------- 完整序列

# 车以 10 m/s 前进；四个地标陆续出现、经过
SEQUENCE = [
    (0.0, [cand("museum", ttp=40, priority=0.9), cand("park", ttp=30, priority=0.5)]),
    (10.0, [cand("museum", ttp=30, priority=0.9), cand("park", ttp=20, priority=0.5)]),
    (20.0, [cand("theatre", ttp=45, priority=0.8)]),  # park 已经过，不再被提议
    (30.0, [cand("theatre", ttp=35, priority=0.8)]),
    (40.0, [cand("theatre", ttp=22, priority=0.8), cand("church", ttp=22, priority=0.6)]),
    (50.0, [cand("theatre", ttp=15, priority=0.8), cand("church", ttp=12, priority=0.6)]),
    (60.0, [cand("church", ttp=2, priority=0.6)]),
    (70.0, []),
]


def test_full_schedule_is_exact():
    s = NarrationScheduler()
    out = []
    for t, props in SEQUENCE:
        ds, adm = s.tick(t, props)
        out += [(t,) + r for r in reasons(ds)]
        if adm:
            seconds = 18.0 if adm.tier is FULL else 6.0
            out += [(t,) + r for r in reasons(s.start(adm, seconds))]
    out += [(70.0,) + r for r in reasons(s.finish(70.0))]

    assert out == [
        (0.0, "museum", "admitted", "full"),
        (0.0, "park", "deferred", None),
        (0.0, "museum", "spoken", "full"),           # 8–26 s
        (10.0, "park", "deferred", None),            # channel_busy
        (20.0, "park", "dropped_expired", None),     # 已不在提议里 → 经过
        (20.0, "theatre", "deferred", None),
        (30.0, "theatre", "suppressed_cooldown", None),  # 26 + 10 = 36
        (40.0, "theatre", "degraded_to_tier", "highlight"),  # window 22 - 10 = 12 < 15
        (40.0, "theatre", "admitted", "highlight"),
        (40.0, "church", "deferred", None),
        (40.0, "theatre", "spoken", "highlight"),    # 48–54 s
        (50.0, "church", "deferred", None),          # channel_busy
        (60.0, "church", "suppressed_cooldown", None),
        (70.0, "church", "dropped_expired", None),
    ]
    assert s.utterances[0].end <= s.utterances[0].must_end_by
    assert all(u.end <= u.must_end_by for u in s.utterances)
    assert min_quiet_gap_s(s.utterances) >= 10.0
