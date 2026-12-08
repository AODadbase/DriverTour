import pytest

from app.agents.decision_log import DecisionLog
from app.agents.scout import MAX_WINDOW_S, arrival_window_s, select_landmark
from tests.agent_fakes import landmark, state


def reasons(log):
    return {r["landmark_id"]: r["reason"] for r in log.records}


def test_selects_nearest_ahead():
    far, near = landmark("far", dlat=0.004), landmark("near", dlat=0.002)
    assert select_landmark(state([far, near])).id == "near"


def test_rejection_reasons():
    log = DecisionLog()
    cands = [
        landmark("done"),
        landmark("skipped"),
        landmark("behind", dlat=-0.002),
        landmark("side", dlat=0.0, dlng=0.003),  # 正东，偏离航向 90°
        landmark("far", dlat=0.01),  # 约 1.1 km
        landmark("close", dlat=0.0005),  # 约 55 m，10 m/s 下只有 5.5 s
        landmark("passing", dlat=0.0001),  # 约 11 m
    ]
    s = state(cands, narrated_ids=["done"], skipped_ids=["skipped"])
    assert select_landmark(s, log) is None
    assert reasons(log) == {
        "done": "already_narrated",
        "skipped": "already_skipped",
        "behind": "behind",
        "side": "behind",
        "far": "out_of_range",
        "close": "too_close",
        "passing": "behind",
    }


def test_wraparound_heading_350_target_slightly_east_of_north():
    s = state([landmark("a", dlat=0.002, dlng=0.0005)], heading=350.0)
    assert select_landmark(s).id == "a"


def test_unknown_heading_selects_nothing():
    assert select_landmark(state([landmark("a")], heading=None)) is None


def test_rejections_logged_only_on_change():
    log = DecisionLog()
    s = state([landmark("b", dlat=-0.002)])
    select_landmark(s, log)
    select_landmark(s, log)
    assert len(log.records) == 1


@pytest.mark.parametrize(
    "dist, speed, expected",
    [(200, 10, 20), (1000, 10, MAX_WINDOW_S), (200, 0, MAX_WINDOW_S), (200, 1.5, MAX_WINDOW_S)],
)
def test_arrival_window(dist, speed, expected):
    assert arrival_window_s(dist, speed) == pytest.approx(expected)


# ---------------------------------------------------------------- Week 3：候选生成

from app.agents.scout import priority_score, propose_candidates  # noqa: E402


def test_propose_ranks_by_priority_and_keeps_close_ones():
    museum = landmark("museum", dlat=0.004)  # 约 444 m
    museum.category = "museum"
    park = landmark("park", dlat=0.002)
    park.category = "park"
    close = landmark("close", dlat=0.0005)  # 约 55 m：Week 2 会判 too_close，Week 3 交给调度器
    s = state([park, museum, close, landmark("behind", dlat=-0.002)])
    props = propose_candidates(s, now=12.0)
    assert [c.id for c in props] == ["museum", "close", "park"]
    assert [c.rank for c in props] == [1, 2, 3]
    assert props[0].proposed_at == 12.0
    by_id = {c.id: c for c in props}
    assert by_id["close"].time_to_pass_s == pytest.approx(5.6, abs=0.1)
    assert by_id["museum"].time_to_pass_s == pytest.approx(44.5, abs=0.2)


def test_propose_excludes_closed_ids():
    s = state([landmark("a"), landmark("b", dlat=0.003)], narrated_ids=["a"])
    assert [c.id for c in propose_candidates(s, now=0.0)] == ["b"]


def test_priority_prefers_category_then_distance():
    assert priority_score("museum", 300, 0) > priority_score("park", 300, 0)
    assert priority_score("park", 100, 0) > priority_score("park", 500, 0)
    assert 0.0 <= priority_score(None, 600, 60) <= priority_score("museum", 0, 0) <= 1.0
