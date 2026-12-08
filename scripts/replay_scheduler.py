"""离线重放调度器：固定地标 + 桩 narrator，不联网、不需要任何 API key。

用于快速调参与回归：同样的输入永远得到同样的调度决策。
默认地标来自 data/fixtures/synthetic_landmarks.json（合成数据，不是真实地点）。

用法：
    python -m scripts.replay_scheduler
    python -m scripts.replay_scheduler --prep-budget 6 --log logs/dry_run.jsonl
    python -m scripts.replay_scheduler --fail syn-theatre-b=no_source
"""

import argparse
import asyncio
import json

from app.agents.decision_log import DecisionLog
from app.agents.state import Landmark
from app.harness.models import HarnessConfig
from app.harness.pipeline import run_pipeline, stub_narrator
from app.services.gpx_parser import parse_gpx_file


async def _no_sleep(_):
    return None


async def main(args: argparse.Namespace) -> None:
    track = parse_gpx_file(args.gpx, track_id="dry-run")
    raw = json.load(open(args.landmarks, encoding="utf-8"))
    pool = [Landmark(**lm) for lm in raw["landmarks"]]
    failures = dict(f.split("=", 1) for f in args.fail)
    cfg = HarnessConfig(prep_budget_s=args.prep_budget)
    log = DecisionLog(args.log)

    async def landmarks_for(_rp):
        return pool

    def show(n):
        print(f"[{n['start']:6.1f}s–{n['end']:6.1f}s] {n['tier']:<9} {n['landmark']}  (must end by {n['must_end_by']}s)")

    result = await run_pipeline(track, landmarks_for, stub_narrator(failures), log, cfg,
                                speed=1000.0, sleep=_no_sleep, on_narration=show)
    print("\nAudit:")
    print(json.dumps(result.summary, ensure_ascii=False, indent=2))
    print(f"\nLog: {args.log}")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--gpx", default="data/sample.gpx")
    p.add_argument("--landmarks", default="data/fixtures/synthetic_landmarks.json")
    p.add_argument("--prep-budget", type=float, default=HarnessConfig().prep_budget_s)
    p.add_argument("--fail", action="append", default=[], help="模拟某地标讲解失败，如 syn-theatre-b=no_source")
    p.add_argument("--log", default="logs/dry_run.jsonl")
    asyncio.run(main(p.parse_args()))
