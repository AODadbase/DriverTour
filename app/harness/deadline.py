"""到达 / 经过时间估计，以及把剩余时间预算作为子截止时间传进异步调用。

两种时间：
- 行驶时间（模拟秒）：调度器使用，由调用方传入 now，保证确定性；
- 墙钟时间（time.monotonic）：Deadline 使用，真正限制 Wikipedia / LLM 调用的耗时。
"""

import asyncio
import math
import time
from typing import Awaitable, Callable, Optional, TypeVar

from app.geo.bearing import MIN_HEADING_SPEED_MPS, angle_diff

T = TypeVar("T")


def along_track_m(distance_m: float, heading: float, bearing_to_target: float) -> float:
    """地标在当前航向上的投影距离；正数在前方，<= 0 表示已经经过（或在正侧方）。"""
    return distance_m * math.cos(math.radians(angle_diff(heading, bearing_to_target)))


def time_to_pass_s(along_m: float, speed_mps: float, max_horizon_s: float) -> float:
    """按当前车速，再过多少秒经过该地标。低速时视为短时间内不会经过，取上限。"""
    if along_m <= 0:
        return 0.0
    if speed_mps < MIN_HEADING_SPEED_MPS:
        return max_horizon_s
    return min(along_m / speed_mps, max_horizon_s)


class DeadlineExceeded(Exception):
    pass


class Deadline:
    """墙钟截止时间。child(share) 把剩余时间的一部分分给子调用，且不会晚于父截止时间。"""

    def __init__(self, expires_at: float, clock: Callable[[], float] = time.monotonic):
        self.expires_at = expires_at
        self._clock = clock

    @classmethod
    def after(cls, seconds: float, clock: Callable[[], float] = time.monotonic) -> "Deadline":
        return cls(clock() + seconds, clock)

    def remaining(self) -> float:
        return max(0.0, self.expires_at - self._clock())

    def expired(self) -> bool:
        return self.remaining() <= 0

    def child(self, share: float = 1.0) -> "Deadline":
        if not 0 < share <= 1:
            raise ValueError("share must be in (0, 1]")
        return Deadline(self._clock() + share * self.remaining(), self._clock)

    async def run(self, aw: Awaitable[T]) -> T:
        """在剩余时间内等待 aw；超时取消并抛 DeadlineExceeded。剩余 <= 0 时不执行。"""
        remaining = self.remaining()
        if remaining <= 0:
            if asyncio.iscoroutine(aw):
                aw.close()  # 避免 "coroutine was never awaited"
            raise DeadlineExceeded("no time left")
        try:
            return await asyncio.wait_for(aw, timeout=remaining)
        except asyncio.TimeoutError as e:
            raise DeadlineExceeded(f"exceeded {remaining:.2f}s budget") from e


def deadline_from_config(config: Optional[dict]) -> Optional[Deadline]:
    """从 LangGraph 的 RunnableConfig 里取出 Deadline（没有则返回 None，即不限时）。"""
    if not config:
        return None
    return (config.get("configurable") or {}).get("deadline")


async def run_with(deadline: Optional[Deadline], aw: Awaitable[T], share: float = 1.0) -> T:
    """有截止时间就用 deadline.child(share) 包住调用，没有就直接 await。"""
    if deadline is None:
        return await aw
    return await deadline.child(share).run(aw)
