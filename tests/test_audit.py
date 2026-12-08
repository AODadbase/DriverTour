"""审计：实际经过时间、超时检测、airtime 占比、安静间隔。"""

from datetime import datetime, timedelta, timezone

import pytest

from app.agents.state import Landmark
from app.harness.audit import (
    actual_pass_time, find_overruns, max_airtime_ratio, min_quiet_gap_s, track_timeline, unaccounted,
)
from app.harness.models import NarrationTier, ReasonCode, ScheduleDecision, Utterance
from app.models.schemas import GPSPoint, Track

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def northbound_track():
    """每 10 s 向北约 111 m（约 11 m/s），共 10 个点。"""
    pts = [GPSPoint(lat=40.0 + 0.001 * i, lng=-88.0, timestamp=T0 + timedelta(seconds=10 * i)) for i in range(10)]
    return Track(id="t", points=pts, total_distance_m=1000.0)


LM = Landmark(id="a", name="A", lat=40.005, lng=-88.0003)  # 约 555 m 以北，略偏西


def utt(start, end, id_="a"):
    return Utterance(candidate_id=id_, name=id_, tier=NarrationTier.FULL, start=start, end=end, must_end_by=end)


def test_actual_pass_time_is_about_50s():
    t = actual_pass_time(track_timeline(northbound_track()), LM, 0.0)
    assert 48.0 <= t <= 51.0


def test_overrun_detected():
    tl = track_timeline(northbound_track())
    assert find_overruns([utt(20, 40)], {"a": LM}, tl) == []
    over = find_overruns([utt(40, 60)], {"a": LM}, tl)
    assert len(over) == 1 and over[0]["end"] == 60


def test_airtime_ratio_and_gaps():
    us = [utt(0, 20), utt(30, 50), utt(70, 80)]
    assert max_airtime_ratio(us, 120.0) == pytest.approx(50 / 120, abs=1e-3)
    assert max_airtime_ratio(us, 40.0) == pytest.approx(30 / 40)
    assert min_quiet_gap_s(us) == 10.0
    assert min_quiet_gap_s([]) is None


def test_unaccounted():
    def d(cid, reason):
        return ScheduleDecision(t=0, candidate_id=cid, name=cid, action="x", reason=reason)

    ds = [d("a", ReasonCode.ADMITTED), d("b", ReasonCode.DEFERRED), d("c", ReasonCode.DROPPED_EXPIRED),
          d("c", ReasonCode.DROPPED_EXPIRED)]
    assert unaccounted(["a", "b", "c"], ds) == ["b", "c"]
