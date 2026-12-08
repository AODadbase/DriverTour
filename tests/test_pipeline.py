"""端到端（离线）：示例 GPX + 合成地标 + 桩 narrator，检查验收标准 A1/A3/A4/A5。"""

import asyncio
import json
from pathlib import Path

from app.agents.decision_log import DecisionLog
from app.agents.state import Landmark
from app.harness.models import HarnessConfig
from app.harness.pipeline import run_pipeline, stub_narrator
from app.services.gpx_parser import parse_gpx_file

ROOT = Path(__file__).resolve().parents[1]


async def _no_sleep(_):
    return None


def run(failures=None, cfg=None):
    track = parse_gpx_file(str(ROOT / "data/sample.gpx"), track_id="t")
    pool = [Landmark(**lm) for lm in json.loads((ROOT / "data/fixtures/synthetic_landmarks.json").read_text())["landmarks"]]

    async def landmarks_for(_):
        return pool

    log = DecisionLog()
    result = asyncio.run(run_pipeline(track, landmarks_for, stub_narrator(failures), log, cfg or HarnessConfig(),
                                      speed=1000.0, sleep=_no_sleep))
    return result, log


def test_full_replay_meets_acceptance_criteria():
    result, log = run()
    s = result.summary
    assert s["overruns"] == []                              # A1
    assert s["max_airtime_ratio"] <= 0.6                    # A3
    assert s["min_quiet_gap_s"] >= 10.0                     # A3
    assert s["degraded_to"]                                 # A4
    assert s["unaccounted"] == []                           # A5
    assert s["counts"].get("dropped_expired", 0) >= 1
    assert log.records[-1]["reason"] == "audit"
    assert all(n["end"] <= n["must_end_by"] for n in result.narrations)


def test_replay_is_deterministic():
    a, _ = run()
    b, _ = run()
    assert a.narrations == b.narrations and a.summary == b.summary


def test_failed_narration_releases_channel():
    result, log = run(failures={"syn-museum-a": "no_source"})
    rel = [r for r in log.records if r["reason"] == "released"]
    assert rel and rel[0]["landmark_id"] == "syn-museum-a" and rel[0]["detail"] == "no_source"
    assert "Synthetic Museum A" not in [n["landmark"] for n in result.narrations]
    assert result.summary["unaccounted"] == []


def test_large_prep_budget_forces_silence_but_never_overruns():
    for prep in (4.0, 8.0, 14.0, 20.0):
        result, _ = run(cfg=HarnessConfig(prep_budget_s=prep))
        assert result.summary["overruns"] == [], prep
        assert result.summary["unaccounted"] == [], prep
    slow, _ = run(cfg=HarnessConfig(prep_budget_s=20.0))
    assert slow.summary["degraded_to"].get("silence", 0) >= 1


def test_graph_narrator_reports_failure_reason():
    """make_graph_narrator：图里 researcher 找不到来源时，调度器收到 released(no_source)。"""
    import httpx
    import respx

    from app.agents.graph import build_graph
    from app.agents.researcher import WikipediaClient
    from app.harness.pipeline import make_graph_narrator
    from tests.agent_fakes import FakeLLM

    track = parse_gpx_file(str(ROOT / "data/sample.gpx"), track_id="t")
    pool = [Landmark(id="m", name="Synthetic Museum A", category="museum", lat=40.1168, lng=-88.2380)]

    async def landmarks_for(_):
        return pool

    async def go():
        log = DecisionLog()
        with respx.mock:
            respx.get("https://en.wikipedia.org/w/api.php").respond(json={"query": {"geosearch": []}})
            async with httpx.AsyncClient() as http:
                graph = build_graph(FakeLLM(), WikipediaClient(http, user_agent="t"), log, with_scout=False)
                result = await run_pipeline(track, landmarks_for, make_graph_narrator(graph, log), log,
                                            speed=1000.0, sleep=_no_sleep)
        return result, log

    result, log = asyncio.run(go())
    assert result.narrations == []
    rel = [r for r in log.records if r["node"] == "scheduler" and r["reason"] == "released"]
    assert rel[0]["detail"] == "no_source"
    assert result.summary["unaccounted"] == []
