"""经过时间估计与截止时间传播。"""

import asyncio

import pytest

from app.harness.deadline import Deadline, DeadlineExceeded, along_track_m, run_with, time_to_pass_s


def test_along_track_straight_ahead():
    assert along_track_m(300, 0.0, 0.0) == pytest.approx(300)


def test_along_track_off_axis_is_shorter():
    assert along_track_m(300, 0.0, 60.0) == pytest.approx(150)


def test_along_track_wraparound():
    assert along_track_m(300, 350.0, 10.0) == pytest.approx(300 * 0.9396926, rel=1e-6)


def test_along_track_side_is_zero():
    assert along_track_m(300, 0.0, 90.0) == pytest.approx(0, abs=1e-9)


@pytest.mark.parametrize("along, speed, expected", [
    (200, 10, 20), (0, 10, 0), (-5, 10, 0), (200, 1.0, 60), (5000, 10, 60),
])
def test_time_to_pass(along, speed, expected):
    assert time_to_pass_s(along, speed, max_horizon_s=60) == pytest.approx(expected)


class FakeClock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_child_never_outlives_parent():
    clock = FakeClock()
    parent = Deadline.after(10.0, clock)
    child = parent.child(0.4)
    assert child.remaining() == pytest.approx(4.0)
    clock.t += 3
    assert child.child(1.0).remaining() == pytest.approx(1.0)
    assert parent.remaining() == pytest.approx(7.0)
    with pytest.raises(ValueError):
        parent.child(1.5)


def test_run_times_out():
    async def slow():
        await asyncio.sleep(1.0)

    with pytest.raises(DeadlineExceeded):
        asyncio.run(Deadline.after(0.02).run(slow()))


def test_run_with_no_time_left_does_not_start():
    started = []

    async def work():
        started.append(1)

    clock = FakeClock()
    d = Deadline.after(1.0, clock)
    clock.t += 5
    with pytest.raises(DeadlineExceeded):
        asyncio.run(d.run(work()))
    assert started == []


def test_run_with_none_deadline_just_awaits():
    async def work():
        return 42

    assert asyncio.run(run_with(None, work())) == 42
