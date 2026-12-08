# Week 3 Design Doc：讲解调度器与实时仲裁（Narration Scheduler & Real-Time Arbitration）

> 作者：Wang Zhi Neng
> 日期：2026-12-08
> 分支：`week-3-narration-scheduler`（基于 `week-2-agent-team`）
> 状态：Draft

---

## 1. 背景（Context）

### 现状

Week 2 交付了 Scout → Researcher → Writer → Checker 的 LangGraph 管道，能把前方地标变成有来源的讲解词。但"要不要讲、先讲哪个、讲多长"这三件事仍然分散在各处，而且大多是隐式的：

| 问题 | Week 2 的做法 | 缺陷 |
|---|---|---|
| 讲哪个 | Scout 只返回距离最近的**一个**地标 | 没有优先级；同时出现多个地标时，其余的直接丢掉，也不留日志 |
| 什么时候讲 | `run_tour.py` 里一个 `busy_until` 变量 | 没有冷却间隔、没有总播报占比上限，逻辑埋在脚本里，无法单测 |
| 讲多长 | Writer 用 `distance / speed` 算窗口，**生成之后**再截断 | LLM 调用已经花出去了才发现来不及；也没有考虑生成本身的耗时 |
| 来不及怎么办 | 窗口 < 8 s 时 Scout 直接拒绝 | 只有"讲 / 不讲"两档，没有"讲短一点" |
| 生成太慢怎么办 | 无 | LLM 慢的时候，讲解可能在车已经开过地标之后才开始 |

### 本周要解决的问题

只有一个音频通道，车速在变，LLM 延迟不可控。Prompt 管不了这些——模型没有全局时钟、看不到队列、也不知道喇叭现在有没有在响。所以本周建一个**确定性的调度器（harness）**：

> **模型负责提议，代码负责裁决。**（Model proposes, code disposes.）
> Scout 给出候选列表；调度器用纯代码决定讲不讲、讲哪个、讲到哪一档；LLM 只在被准入之后、在给定的时间预算内写稿。

## 2. 目标与非目标（Goals and Non-goals）

### Goals（仅本周）

1. `app/harness/models.py`：`Candidate`、`NarrationTier`、`ScheduleDecision` 等 Pydantic 模型，所有决策带显式 reason code。
2. `app/harness/deadline.py`：根据速度和航向估计"经过时间"，并把剩余时间预算作为子截止时间（sub-deadline）传进 Wikipedia / LLM 调用，超时即取消。
3. `app/harness/scheduler.py`：准入控制（admission control）、降级阶梯（FULL → HIGHLIGHT → SILENCE）、单通道仲裁 + 带 TTL 的延迟队列、播报占比（airtime）与冷却间隔。
4. Scout 重构为**候选生成器**：输出排好序的候选列表，不再做"来不及"判断。
5. Writer 支持分档 prompt（FULL / HIGHLIGHT），按调度器给的 `budget_s` 控制长度。
6. 管道整合：重放事件 → Scout 候选 → Scheduler → Researcher / Writer / Checker（按准入的档位）。
7. `tests/test_scheduler.py`：用固定的合成事件序列测试调度器，**零 LLM 调用、零网络**。
8. `logs/run.jsonl` 记录每一条调度决策（时间、候选 id、动作、档位、原因）。

### Non-goals（明确不做）

- 真实 TTS 与音频播放 — 理由：本周的"播放"是时间轴上的区间 `[start, end]`，用 `est_seconds` 模拟，足以验证调度正确性。
- 讲解被打断 / 抢占（preemption） — 理由：单通道 + 不打断是更简单且对司机更友好的策略；抢占需要 TTS 支持中途停止，留到有真实音频之后。
- 用 LLM 打分"这个地标值不值得讲" — 理由：本周的优先级必须确定、可单测；兴趣模型后续再加，并且只能作为输入特征，不能做最终裁决。
- 多车道 / 路网级别的"经过时间"预测 — 理由：用当前航向上的沿航迹投影 + 安全余量已经足够；路网匹配成本高。
- 修改 FastAPI 接口 — 理由：调度器只在 `run_tour` 管道中使用。

## 3. 验收标准（Acceptance criteria）

| # | 标准 | 如何验证 |
|---|---|---|
| A1 | **零超时（Zero overrun）**：所有被准入并播放的讲解，都在车辆真正经过对应地标之前结束 | `app/harness/audit.py::find_overruns` 用 GPX 轨迹插值出每个地标的**实际**经过时间，与每段讲解的 `end` 比较。每次运行结束写一条 `node=harness, reason=audit` 日志，`overruns == []`；`tests/test_audit.py` 覆盖 |
| A2 | **确定性验证**：合成测试能断言调度器的**完整输出序列**，不联网、不调用模型 | `pytest tests/test_scheduler.py`；测试文件不 import 任何 LLM / httpx；`test_full_schedule_is_exact` 断言整段决策序列 |
| A3 | **播报纪律**：任意 120 s 滑动窗口内讲话时长 ≤ 60%；相邻两段讲解之间安静 ≥ 10 s | audit 日志字段 `max_airtime_ratio ≤ 0.6`、`min_quiet_gap_s ≥ 10`；`test_airtime_cap_*`、`test_cooldown_*` |
| A4 | **降级可见**：整趟行程中至少有一个候选因车速 / 窗口降到 HIGHLIGHT 或 SILENCE | `grep '"degraded_to_tier"' logs/run.jsonl`；`test_degrades_to_highlight`、`test_degrades_to_silence` |
| A5 | **过期有记录**：每个进入队列但没有被准入的候选，都有且只有一条 `dropped_expired` | audit 字段 `unaccounted == []`（"每个入队的候选恰好以 admitted 或 dropped_expired 离开一次"）；`test_every_candidate_exits_exactly_once` |
| A6 | **截止时间生效**：生成超过预算时被取消，不会占用通道 | `test_deadline.py`（假 LLM sleep 超时 → `cancelled_deadline`，通道立即释放） |
| A7 | **文档与代码一致**：本文第 4.4 节的模型与代码逐字段一致 | `pytest tests/test_state_doc.py` |
| A8 | **面试答辩**：能说清楚为什么运行时仲裁必须写在确定性代码里而不是 system prompt 里 | 见第 5 节最后一段 |

**"完成"的标准**：在干净环境下 `pytest` 全部通过，且一次完整重放（`scripts/run_tour.py` 真实运行，或 `scripts/replay_scheduler.py` 离线运行）的 audit 日志满足 A1、A3、A4、A5；否则需要 reviewer 书面豁免。

## 4. 设计方案（Proposed design）

### 4.1 总体思路与控制流

```
GPX ─▶ Replayer ─▶ HeadingTracker ─▶ 候选池（每 400 m 刷新 Mapbox）
                                         │  每个 ping
                                         ▼
                         Scout.propose_candidates()      纯计算：前方 / 未结束 / 在范围内 → 打分排序
                                         │  List[Candidate]（含 time_to_pass_s）
                                         ▼
                ┌──────────── NarrationScheduler.tick(now, proposals) ───────────┐
                │ ① 合并候选进队列  ② 清理过期（已经过 / 离开前方 / TTL）       │
                │ ③ 通道忙？→ deferred   ④ 冷却中？→ suppressed_cooldown       │
                │ ⑤ 按优先级逐个做准入：窗口 & airtime → 选档位                  │
                │      FULL → admitted / HIGHLIGHT → degraded + admitted        │
                │      SILENCE → degraded_to_tier(silence) 或 suppressed_airtime │
                └─────────────────────────────────────────────────────────────────┘
                                         │  Admission(tier, budget_s, deadline)
                                         ▼
          Deadline(prep_budget_s) ──▶ LangGraph：researcher ─▶ writer(tier) ⇄ checker
                (子截止时间经 config 传入每个节点；超时 → cancelled_deadline)
                                         │
                       script ─▶ scheduler.start()  → spoken，占用通道 [start, end]
                       None   ─▶ scheduler.release() → released / cancelled_*，通道立即释放
                                         │
                                         ▼
                        logs/run.jsonl（每条决策一行） + 结束时 audit 汇总
```

谁调用谁：`app/harness/pipeline.py::run_pipeline` 是唯一的主循环。它对每个重放点依次调用 Scout（纯函数）→ `scheduler.tick`（纯函数，只读写调度器自身状态）→ 如有准入，再调用注入的 `narrate` 回调。真实运行时 `narrate` 是 LangGraph（从 researcher 开始，scout 已经在图外跑过了）；离线重放和测试中是一个不联网的桩函数。调度器本身**不知道** LLM 的存在，它只看到"准入了一个候选"和"它最终讲了几秒 / 没讲成"。

**时间模型**：调度器所有时间都是**行驶时间**（重放的模拟秒数，`now`）。准入时预留 `prep_budget_s` 给检索 + 写稿 + 核验，因此讲解在 `speak_at = now + prep_budget_s` 开始，于 `speak_at + est_seconds` 结束。同一个 `prep_budget_s` 同时作为墙钟（wall-clock）截止时间传给 LLM / Wikipedia 调用——超时就取消，所以"模拟时间里假设的准备时间"永远不会被真实延迟突破。

### 4.2 关键组件

| 组件 | 文件 | 纯函数？ | 职责 |
|---|---|---|---|
| 数据模型 | `app/harness/models.py` | 是 | `NarrationTier`、`ReasonCode`、`Candidate`、`ScheduleDecision`、`Admission`、`Utterance`、`HarnessConfig` |
| 截止时间 | `app/harness/deadline.py` | 估算部分是 | `along_track_m`、`time_to_pass_s`；`Deadline`（墙钟）+ `child(share)` + `run(coro)`；`DeadlineExceeded` |
| 调度器 | `app/harness/scheduler.py` | 是（时钟由调用方传入） | 队列、准入、降级、仲裁、airtime、冷却；每次调用返回 `List[ScheduleDecision]` |
| 审计 | `app/harness/audit.py` | 是 | 实际经过时间（GPX 插值）、超时检查、最大 airtime 占比、最小安静间隔、出队账目 |
| 管道 | `app/harness/pipeline.py` | 否 | 主循环；把决策写进 `DecisionLog`；结束时写 audit |
| Scout（重构） | `app/agents/scout.py` | 是 | 新增 `propose_candidates()` → 排好序的 `List[Candidate]`；`select_landmark()` 保留（Week 2 兼容） |
| Writer（分档） | `app/agents/writer.py` | 否 | `FULL` / `HIGHLIGHT` 两套 prompt；`max_words = floor(budget_s × 2.5)` |
| 节点截止时间 | `researcher.py` / `writer.py` / `checker.py` | 否 | 从 LangGraph `config["configurable"]["deadline"]` 取子截止时间包住外部调用 |
| 入口 | `scripts/run_tour.py`、`scripts/replay_scheduler.py` | 否 | 真实运行（Mapbox + Wikipedia + DeepSeek）/ 离线重放（固定地标 + 桩 narrator） |

### 4.3 关键逻辑

#### 4.3.1 经过时间（time to pass）

Week 2 用直线距离 / 速度。但一个在 300 m 外、偏离航向 50° 的地标，车会比直线距离暗示的更早"经过"它。本周改为**沿航迹投影**：

```python
along_track_m  = distance_m * cos(angle_diff(heading, bearing_to_poi))   # 前方为正
time_to_pass_s = along_track_m / speed_mps          if speed_mps >= 2.0
               = cfg.max_horizon_s (60 s)           otherwise          # 停车 / 缓行：视为不会很快经过
time_to_pass_s = min(time_to_pass_s, cfg.max_horizon_s)
```

`along_track_m ≤ 0`（或距离 < 20 m）即视为"已经过"，Scout 不再提议它，调度器据此把它从队列里清掉。

#### 4.3.2 优先级（Scout 打分，调度器使用）

确定性、可解释、范围 [0, 1]：

```python
priority = 0.6 * category_weight(category)          # museum 1.0, historic_site/monument 0.9, theatre 0.8,
                                                    # university 0.7, place_of_worship 0.6, park 0.5, 其他 0.4
         + 0.25 * (1 - distance_m / MAX_RANGE_M)    # 越近越优先
         + 0.15 * (1 - |angle_diff| / CONE_DEG)     # 越在正前方越优先
```

仲裁排序键：`(-priority, time_to_pass_s, landmark_id)`——优先级相同时先讲更快经过的，最后按 id 保证完全确定。

#### 4.3.3 档位与准入（admission control + degradation ladder）

| 档位 | 时长 | 字数（2.5 词/秒） | Writer prompt |
|---|---|---|---|
| `FULL` | 15–20 s | 37–50 词 | 2–4 句，最有趣的放第一句 |
| `HIGHLIGHT` | 5–7 s | 12–17 词 | 只讲一句：最有趣的那个事实 |
| `SILENCE` | 0 s | — | 不调用 LLM |

对队列中按优先级排序的每个候选：

```python
speak_at   = now + cfg.prep_budget_s
window_s   = time_to_pass_s - cfg.prep_budget_s - cfg.safety_margin_s   # = 经过时刻 - 余量 - 开讲时刻
airtime_s  = cfg.airtime_cap * cfg.airtime_window_s - used(speak_at - W, speak_at)
avail_s    = min(window_s, airtime_s)

if   avail_s >= FULL.min_s:      tier, budget = FULL,      min(avail_s, FULL.max_s)
elif avail_s >= HIGHLIGHT.min_s: tier, budget = HIGHLIGHT, min(avail_s, HIGHLIGHT.max_s)
                                 cause = "window" if window_s < FULL.min_s else "airtime"
else:                            tier = SILENCE
```

- **FULL** → `admitted(tier=full)`。
- **HIGHLIGHT** → 先记 `degraded_to_tier(tier=highlight, cause=window|airtime)`，再记 `admitted(tier=highlight)`。
- **SILENCE 且原因是窗口**（`window_s < HIGHLIGHT.min_s`）→ `degraded_to_tier(tier=silence, cause=window)`：本 tick 刻意保持沉默；候选**留在队列**，最终以 `dropped_expired` 离开（如果车停下来、窗口变大，下一 tick 会重新评估）。
- **SILENCE 且原因是 airtime** → `suppressed_airtime`：留在队列，等滚动窗口释放额度。
- 一个候选被准入后，本 tick 其余候选记 `deferred(detail=lower_priority)`。每个 tick 最多准入一个。

准入发生在**调用 LLM 之前**：来不及的候选根本不会花 token。

#### 4.3.4 队列生命周期（状态机）

```
                    propose (首次)                         仲裁胜出 & tier ∈ {FULL, HIGHLIGHT}
   (不存在) ───────────────────────▶ QUEUED ───────────────────────────────────────▶ ADMITTED ──▶ 离开队列
                                      │  ▲                                                │
                    deferred /         │  │ 每个 tick 重新评估                              ├─ start()  → SPOKEN      (spoken)
                    suppressed_* /     └──┘                                                ├─ release()→ RELEASED    (no_source / failed_check …)
                    degraded(silence)                                                      └─ 超时     → CANCELLED   (cancelled_deadline / cancelled_overrun)
                                      │
                                      │ 不再被提议（已经过 / 转出前方扇形）、TTL 到期、行程结束
                                      ▼
                                  EXPIRED（dropped_expired，cause = passed | ttl | end_of_track）──▶ 离开队列
```

不变量：

1. **出队恰好一次**：每个进入队列的 id，恰好以 `admitted` 或 `dropped_expired` 离开一次；离开后进入 `closed_ids`，**永不重新入队**（Scout 也不再提议它）。
2. **TTL**：`now - enqueued_at > cfg.defer_ttl_s (30 s)` → `dropped_expired(cause=ttl)`。
3. 状态类日志（`deferred` / `suppressed_*` / `degraded_to_tier(silence)`）**按 (候选, reason, tier) 变化才写**，避免每个 ping 刷屏；`admitted` / `dropped_expired` / `spoken` 等终态每次都写。

#### 4.3.5 单通道与冷却（cooldown）

```python
busy      = reserved is not None or now < last_utterance.end         # 已准入未开讲 或 正在讲
cooling   = now < last_utterance.end + cfg.quiet_gap_s               # 10 s 冷却
if busy:    所有排队候选 → deferred(detail=channel_busy);    不准入
elif cooling: 所有排队候选 → suppressed_cooldown;            不准入
else:       仲裁（4.3.3）
```

因为开讲时刻是 `now + prep_budget_s`，实际安静间隔 ≥ `quiet_gap_s + prep_budget_s`，严格满足"≥ 10 s"。

#### 4.3.6 Airtime（播报占比）为什么不会超

准入时要求讲话时长 `d ≤ cap·W − used(s−W, s)`（`s` = 开讲时刻）。对任何结束于 `T ∈ [s, s+d]` 的窗口：`used(T−W, T) ≤ used(s−W, s) + d ≤ cap·W`；结束于更晚时刻的窗口同理，并由后续每次准入的同一检查归纳保证。所以**任何** 120 s 窗口内占比都 ≤ 60%，不依赖 tick 的频率。

#### 4.3.7 截止时间传播（deadline propagation）

```python
deadline = Deadline.after(cfg.prep_budget_s)                # 墙钟
graph.ainvoke(state, config={"configurable": {"deadline": deadline}})

researcher: async with deadline.child(0.4)  → Wikipedia geosearch + summary
writer:     deadline.child(0.6).run(llm(...))               # 剩余时间的 60%，其余留给 checker
checker:    deadline.run(llm(...))                           # 用完剩余
child(share) = Deadline(expires_at = now + share * parent.remaining())  且不晚于 parent
run(coro)    = asyncio.wait_for(coro, remaining)；remaining ≤ 0 时直接抛 DeadlineExceeded，不发请求
```

任一节点 `DeadlineExceeded` → 日志 `deadline_exceeded`，`script = None`，图走到 END；管道调用 `scheduler.release(..., CANCELLED_DEADLINE)`，**通道立即释放**，不占 airtime。Checker 打回重写同样受同一个截止时间约束——时间不够就不重写。

此外，`scheduler.start()` 会再检查一次 `est_seconds ≤ budget_s`，不满足则 `cancelled_overrun`（Writer 的按句截断应保证这永远不会发生，这里是第二道防线）。

#### 4.3.8 默认参数（`HarnessConfig`）

| 参数 | 默认值 | 说明 |
|---|---|---|
| `prep_budget_s` | 8.0 | 检索 + 写稿 + 核验的总预算（模拟秒 = 墙钟秒） |
| `safety_margin_s` | 2.0 | 讲完到经过之间的余量，吸收加速带来的误差 |
| `quiet_gap_s` | 10.0 | 冷却间隔 |
| `airtime_window_s` / `airtime_cap` | 120.0 / 0.6 | 滚动窗口与占比上限 |
| `defer_ttl_s` | 30.0 | 排队最长时间 |
| `max_horizon_s` | 60.0 | 经过时间上限（停车时使用） |
| FULL / HIGHLIGHT | 15–20 s / 5–7 s | 档位时长 |

### 4.4 数据模型（与代码逐字段一致，`tests/test_state_doc.py` 校验）

`app/harness/models.py`：

```python
class NarrationTier(str, Enum):       FULL = "full";  HIGHLIGHT = "highlight";  SILENCE = "silence"
class ReasonCode(str, Enum):          ADMITTED, DEFERRED, DROPPED_EXPIRED, SUPPRESSED_COOLDOWN, SUPPRESSED_AIRTIME,
                                      DEGRADED_TO_TIER, SPOKEN, RELEASED, CANCELLED_DEADLINE, CANCELLED_OVERRUN

class HarnessConfig(BaseModel):
    prep_budget_s: float
    safety_margin_s: float
    quiet_gap_s: float
    airtime_window_s: float
    airtime_cap: float
    defer_ttl_s: float
    max_horizon_s: float
    full_min_s: float
    full_max_s: float
    highlight_min_s: float
    highlight_max_s: float

class Candidate(BaseModel):
    landmark: Landmark
    rank: int                       # Scout 给出的名次，从 1 开始
    priority: float                 # 4.3.2
    distance_m: float
    bearing_deg: float
    along_track_m: float
    time_to_pass_s: float           # 4.3.1
    proposed_at: float              # 行驶时间（秒）

class ScheduleDecision(BaseModel):
    t: float
    candidate_id: str
    name: str
    action: str                     # admit / defer / suppress / degrade / drop / speak / release / cancel
    reason: ReasonCode
    tier: Optional[NarrationTier] = None
    detail: Optional[str] = None    # cause：window / airtime / channel_busy / lower_priority / passed / ttl …
    time_to_pass_s: Optional[float] = None
    window_s: Optional[float] = None
    airtime_s: Optional[float] = None
    budget_s: Optional[float] = None

class Admission(BaseModel):
    candidate: Candidate
    tier: NarrationTier
    budget_s: float                 # 讲话时长上限，Writer 按它限字数
    admitted_at: float
    speak_at: float                 # admitted_at + prep_budget_s
    must_end_by: float              # 估计经过时刻 - safety_margin_s

class Utterance(BaseModel):
    candidate_id: str
    name: str
    tier: NarrationTier
    start: float
    end: float
    must_end_by: float
```

`app/agents/state.py` 的变化（只增不改）：

```python
class Script(BaseModel):
    landmark_id: str
    text: str
    word_count: int
    est_seconds: float
    source_url: str
    citations: List[Citation]
    window_s: float                 # 调度器给的 budget_s（Week 2 路径下仍是到达窗口）
    tier: str = "full"              # 新增

class TourState(BaseModel):
    position: GPSPoint
    heading: Optional[float]
    speed_mps: float
    candidates: List[Landmark]
    selected: Optional[Landmark] = None
    research: Optional[Research] = None
    script: Optional[Script] = None
    narrated_ids: List[str] = []
    skipped_ids: List[str] = []
    feedback: Optional[str] = None
    write_attempts: int = 0
    tier: Optional[str] = None      # 新增：调度器准入的档位；None = Week 2 行为
    budget_s: Optional[float] = None  # 新增：讲话时长上限
```

### 4.5 日志格式（`logs/run.jsonl`）

沿用 Week 2 的 `DecisionLog`，调度器决策 `node = "scheduler"`：

```json
{"ts": "...", "t_sim": 140.0, "node": "scheduler", "landmark_id": "poi-krannert", "landmark": "Krannert Center",
 "decision": "degrade", "reason": "degraded_to_tier", "tier": "highlight", "detail": "window",
 "time_to_pass_s": 16.2, "window_s": 6.2, "airtime_s": 72.0, "budget_s": 6.2}
```

结束时一条汇总：`{"node": "harness", "reason": "audit", "overruns": [], "max_airtime_ratio": 0.41, "min_quiet_gap_s": 18.0, "unaccounted": [], "counts": {...}}`。

## 5. 备选方案（Alternatives considered）

| 方案 | 结论 | 理由 |
|---|---|---|
| **把规则写进 system prompt**（"如果时间不够就讲短一点，不要和上一段重叠"） | 否决 | 模型没有时钟、看不到队列和通道状态；即使给它，输出也不可复现、无法单测，且每次判断都要花一次 LLM 调用和延迟 |
| **先生成再截断**（Week 2 的做法） | 否决 | 不该讲的也付了 token 和延迟；生成耗时本身就会吃掉窗口。改为准入在前、按档位生成 |
| **抢占式（高优先级打断正在讲的）** | 暂不做 | 对司机体验差，需要 TTS 支持中途停止；单通道不打断 + 优先级队列已满足本周目标 |
| **冷却期内允许准入、把开讲推迟到冷却结束**（`speak_at = max(now + prep, last_end + gap)`） | 否决 | 能多讲一点，但开讲时刻和准备时间脱钩，截止时间推导更复杂；当前做法的安静间隔天然 ≥ gap + prep，更容易证明 |
| **用直线距离 / 速度做窗口** | 否决 | 侧方地标会被高估窗口，导致"讲完时已经开过去"；沿航迹投影更保守 |
| **SILENCE 直接出队** | 否决 | 车遇红灯停下时窗口会变大，应该给它重新评估的机会；留在队列、最终统一由 `dropped_expired` 出队，也让"出队恰好一次"这条不变量成立 |
| **用 LLM 给候选打兴趣分作为优先级** | 暂不做 | 优先级必须确定、可测；以后可以离线算好作为 `category_weight` 的补充特征 |

**为什么仲裁必须在确定性代码里（A8 答辩要点）**：① 正确性需要全局状态（时钟、队列、通道、过去 120 s 的讲话量），而这些都不在模型的上下文里，就算放进去，模型也不会做精确的算术；② 约束是硬约束（不能超时、不能超过 60%），概率性的模型只能"大概遵守"，而代码可以证明（见 4.3.6）；③ 可测试：同样的输入序列永远得到同样的决策，能在 CI 里零成本回归；④ 成本和延迟：准入在调用模型之前完成，被拒绝的候选不花 token；⑤ 可追责：每个决策都有 reason code，出了问题能定位到具体规则，而不是"模型那次心情不好"。

## 6. 风险与待确认问题（Risks, unknowns, open questions）

- **真实 LLM 延迟 vs. `prep_budget_s`**：DeepSeek 写稿 + 核验两次调用经常 3–8 s；8 s 预算下核验打回重写基本会超时被取消。这是有意的（宁可不讲也不超时），但可能降低讲解数量。`--prep-budget` 可调，PR 中记录真实运行的 `cancelled_deadline` 比例。
- **采样间隔**：示例 GPX 每 10 s 一个点，调度器只在 ping 时 tick，冷却结束后最多晚 10 s 才能准入。真实 GPS 1 Hz 时不是问题。
- **速度突变**：加速会让实际经过时间早于估计。`safety_margin_s = 2 s` 吸收约 20% 的速度变化（以 10 s 窗口计）；audit 用真实轨迹检验，若出现超时就调大余量。
- **TTL 30 s 是否过短**：FULL 讲 20 s + 冷却 10 s 刚好 30 s，排在后面的候选可能刚好过期。先观察日志里 `ttl` 原因的比例再调。
- **"经过"的定义**：用沿航迹投影 ≤ 0；对于道路弯曲的情况（车绕着地标转）可能偏早或偏晚，影响有限。
- **Python 3.9**：继续使用 `Optional[...]` / `List[...]`，不用 `match`、`X | Y`。

## 7. 测试与可观测性计划（Testing and observability plan）

### 自动化测试（全部不联网、不需要 API key）

| 模块 / 函数 | 用例（含边界） | 文件 |
|---|---|---|
| `deadline.time_to_pass_s` / `along_track_m` | 正前方；偏 60°；正侧方 = 0；低速取上限；上限截断 | `tests/test_deadline.py` |
| `Deadline.child` / `run` | 子截止时间不晚于父；超时抛 `DeadlineExceeded`；剩余 ≤ 0 时不执行协程 | `tests/test_deadline.py` |
| `scheduler` 准入 | 窗口充足 → FULL；窗口 7 s → HIGHLIGHT（cause=window）；窗口 3 s → SILENCE 留队；车停下后 SILENCE 恢复为可准入 | `tests/test_scheduler.py` |
| `scheduler` 仲裁 | 高优先级先讲；同分时先讲更快经过的；其余 `deferred(lower_priority)`；每 tick 最多一个 | `tests/test_scheduler.py` |
| `scheduler` 队列 | 不再被提议 → `dropped_expired(passed)`；TTL；行程结束；出队恰好一次；出队后不再入队 | `tests/test_scheduler.py` |
| `scheduler` 通道 / 冷却 / airtime | 讲话中 `deferred(channel_busy)`；冷却中 `suppressed_cooldown`；airtime 不足降为 HIGHLIGHT / `suppressed_airtime`；`release` 立即释放通道且不计 airtime；`start` 超预算 → `cancelled_overrun` | `tests/test_scheduler.py` |
| 完整序列 | 固定的合成事件序列 → 断言**整段**决策列表 | `tests/test_scheduler.py::test_full_schedule_is_exact` |
| `audit` | 实际经过时间插值；超时被检出；airtime 占比与安静间隔计算 | `tests/test_audit.py` |
| `scout.propose_candidates` | 排序、优先级、不做时间过滤、排除已结束的 | `tests/test_scout.py` |
| Writer 分档 | HIGHLIGHT 用单句 prompt 并只保留一句；`budget_s` 决定字数上限；`tier` 写入 Script | `tests/test_writer.py` |
| 图 + 截止时间 | 假 LLM 超时 → `deadline_exceeded`、script 为空；不超时正常通过 | `tests/test_graph.py` |
| 管道 | 用桩 narrator 跑完整个示例 GPX：audit 全部通过 | `tests/test_pipeline.py` |

### 可观测性

- 每条调度决策一行 JSONL（第 4.5 节），从日志就能回答"这个地标为什么没讲 / 为什么只讲了一句"。
- 运行结束打印并记录 audit 汇总：超时列表、最大 airtime 占比、最小安静间隔、各 reason 计数。
- `scripts/replay_scheduler.py` 离线重放（固定地标 + 桩 narrator），不需要任何 key，用于快速调参与回归。

## 8. 交付物（Deliverables）

- `app/harness/models.py`、`deadline.py`、`scheduler.py`（+ `audit.py`、`pipeline.py`）
- 重构后的 `app/agents/scout.py`（候选生成器）与分档的 `app/agents/writer.py`
- `tests/test_scheduler.py`（+ `test_deadline.py`、`test_audit.py`、`test_pipeline.py`）
- 本文档，以及从 `week-3-narration-scheduler` 发起的 draft PR
- `logs/run.jsonl`：一次完整重放的调度决策
