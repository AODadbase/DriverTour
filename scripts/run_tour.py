"""端到端运行：重放 GPX → 刷新周边地标 → Agent 图 → 打印讲解词，决策写入 logs/run.jsonl。

Week 3：每个 ping 由 Scout 给出排序后的候选，调度器（app/harness/scheduler.py）决定讲不讲、讲哪个、
讲到哪一档；只有被准入的候选才调用 Agent 图（从 researcher 开始），并受 prep_budget 截止时间约束。

用法：
    python -m scripts.run_tour
    python -m scripts.run_tour --gpx data/sample.gpx --speed 20   # 按 20 倍速实时重放
"""

import argparse
import asyncio
import json
from pathlib import Path
from typing import Dict, List

import httpx

from app.agents.decision_log import DecisionLog
from app.agents.graph import build_graph
from app.agents.llm import make_deepseek_llm
from app.agents.researcher import WikipediaClient
from app.agents.state import Landmark
from app.config import get_settings
from app.harness.models import HarnessConfig
from app.harness.pipeline import make_graph_narrator, run_pipeline
from app.models.schemas import GPSPoint
from app.services.gpx_parser import parse_gpx_file
from app.services.poi_client import MapboxPOIClient, POIClientError


async def refresh_landmarks(
    client: MapboxPOIClient, center: GPSPoint, radius: int, categories: List[str], pool: Dict[str, Landmark]
) -> None:
    """按多个地标类分类查询周边 POI 并并入候选池；无效分类报一次错后移除。"""
    results = await asyncio.gather(
        *(client.search_nearby(center, radius_m=radius, category=c) for c in categories), return_exceptions=True
    )
    for category, res in zip(list(categories), results):
        if isinstance(res, POIClientError):
            print(f"    !! 分类 {category} 查询失败，后续不再查询：{res}")
            categories.remove(category)
            continue
        for lm in res:
            pool.setdefault(lm.id, lm)


async def main(args: argparse.Namespace) -> None:
    settings = get_settings()
    if not settings.mapbox_access_token:
        raise SystemExit("MAPBOX_ACCESS_TOKEN 未配置")
    llm = make_deepseek_llm(settings)
    categories = [c.strip() for c in (args.categories or settings.landmark_categories).split(",") if c.strip()]
    cfg = HarnessConfig(prep_budget_s=args.prep_budget)

    track = parse_gpx_file(args.gpx, track_id="tour")
    log = DecisionLog(args.log)
    print(f"Track '{track.name}': {len(track.points)} points, {track.total_distance_m:.0f} m")
    print(f"Categories: {', '.join(categories)}   prep budget: {cfg.prep_budget_s}s\n")

    pool: Dict[str, Landmark] = {}
    last_refresh_m = [None]

    def show(n: dict) -> None:
        s = n["script"]
        print(f"\n[{n['start']:6.1f}s–{n['end']:6.1f}s] ▶ {n['tier'].upper():<9} {n['landmark']}  "
              f"({s['word_count']} words, {s['est_seconds']}s / budget {s['window_s']}s, must end by {n['must_end_by']}s)")
        print(f"    {s['text']}")
        print(f"    source: {s['source_url']}")

    async with httpx.AsyncClient(timeout=settings.http_timeout_s) as http:
        poi_client = MapboxPOIClient(
            access_token=settings.mapbox_access_token,
            http_client=http,
            base_url=settings.mapbox_base_url,
            limit=settings.poi_limit,
        )
        graph = build_graph(llm, WikipediaClient(http, settings.wikipedia_user_agent), log, with_scout=False)

        async def landmarks_for(rp) -> List[Landmark]:
            if last_refresh_m[0] is None or rp.cumulative_distance_m - last_refresh_m[0] >= args.refresh_m:
                last_refresh_m[0] = rp.cumulative_distance_m
                before = len(pool)
                await refresh_landmarks(poi_client, rp.point, args.radius, categories, pool)
                print(f"#{rp.index:<3} 刷新地标：新增 {len(pool) - before}，候选池 {len(pool)}")
            return list(pool.values())

        result = await run_pipeline(track, landmarks_for, make_graph_narrator(graph, log), log, cfg,
                                    speed=args.speed, on_narration=show)

    out = Path(args.log).with_name("scripts.json")
    out.write_text(json.dumps(result.narrations, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\nAudit:")
    print(json.dumps(result.summary, ensure_ascii=False, indent=2))
    print(f"\n完成：{len(result.narrations)} 段讲解。日志 {args.log}，讲解词 {out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--gpx", default="data/sample.gpx")
    parser.add_argument("--speed", type=float, default=1000.0, help="重放倍速；默认基本不等待")
    parser.add_argument("--refresh-m", type=float, default=400.0, help="每行驶多少米刷新一次地标")
    parser.add_argument("--radius", type=int, default=600, help="地标查询半径（米）")
    parser.add_argument("--categories", default=None, help="逗号分隔的 Mapbox 分类，默认 LANDMARK_CATEGORIES")
    parser.add_argument("--prep-budget", type=float, default=HarnessConfig().prep_budget_s,
                        help="检索 + 写稿 + 核验的截止时间（秒）")
    parser.add_argument("--log", default="logs/run.jsonl")
    asyncio.run(main(parser.parse_args()))
