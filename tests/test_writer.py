import asyncio

from app.agents.decision_log import DecisionLog
from app.agents.llm import LLMError
from app.agents.state import Citation
from app.agents.writer import ScriptDraft, fit_to_window, make_writer_node
from tests.agent_fakes import RESEARCH, FakeLLM, landmark, state

LM = landmark("a", dlat=0.002)  # 约 222 m，10 m/s → 22.2 s → 最多 55 词


def draft(*sentences):
    return ScriptDraft(citations=[Citation(sentence=s, fact_indices=idx) for s, idx in sentences])


def run_writer(llm, **kw):
    log = DecisionLog()
    s = state([LM], selected=LM, research=RESEARCH, **kw)
    return asyncio.run(make_writer_node(llm, log)(s)), log


def test_script_fields_are_filled_by_code():
    llm = FakeLLM(ScriptDraft=[draft(("This is an art museum.", [1]), ("It opened in 1950.", [2]))])
    update, log = run_writer(llm)

    script = update["script"]
    assert script.source_url == RESEARCH.source_url
    assert script.text == "This is an art museum. It opened in 1950."
    assert script.word_count == 9
    assert script.est_seconds == 3.6
    assert script.window_s == 22.2
    assert script.est_seconds <= script.window_s
    assert log.records[-1]["reason"] == "written"
    # LLM 只看到了事实，没看到 URL
    assert RESEARCH.source_url not in llm.calls[0][2]
    assert "1. The Test Museum is an art museum." in llm.calls[0][2]


def test_out_of_range_citation_is_bad_output_and_retries():
    llm = FakeLLM(ScriptDraft=[draft(("It is famous.", [7]))])
    update, log = run_writer(llm)
    assert update["script"] is None
    assert "out of range" in update["feedback"]
    assert log.records[-1]["reason"] == "bad_output"


def test_second_bad_output_gives_up():
    llm = FakeLLM(ScriptDraft=[LLMError("timeout")])
    update, log = run_writer(llm, write_attempts=1)
    assert update["script"] is None
    assert update["skipped_ids"] == ["a"]
    assert log.records[-1]["decision"] == "skip"


def test_truncates_to_window_by_whole_sentences():
    cites = [Citation(sentence="one two three four five", fact_indices=[1])] * 3
    assert len(fit_to_window(cites, 12)) == 2
    assert fit_to_window(cites, 4) == []


def test_too_long_first_sentence_is_skipped():
    long_sentence = " ".join(["word"] * 80) + "."
    update, log = run_writer(FakeLLM(ScriptDraft=[draft((long_sentence, [1]))]))
    assert update["script"] is None
    assert log.records[-1]["reason"] == "too_long"


# ---------------------------------------------------------------- Week 3：分档


def test_highlight_tier_uses_one_sentence_prompt_and_keeps_one_sentence():
    llm = FakeLLM(ScriptDraft=[draft(("This is an art museum.", [1]), ("It opened in 1950.", [2]))])
    update, _ = run_writer(llm, tier="highlight", budget_s=7.0)
    script = update["script"]
    assert script.tier == "highlight"
    assert script.text == "This is an art museum."
    assert script.window_s == 7.0
    assert "exactly ONE short sentence" in llm.calls[0][1]
    assert "at most 17 words" in llm.calls[0][1]  # floor(7 × 2.5)


def test_full_tier_budget_overrides_arrival_window():
    long = " ".join(["word"] * 40) + "."
    llm = FakeLLM(ScriptDraft=[draft(("This is an art museum.", [1]), (long, [2]))])
    update, _ = run_writer(llm, tier="full", budget_s=15.0)  # 37 词上限，第二句被删
    script = update["script"]
    assert script.tier == "full" and script.text == "This is an art museum."
    assert script.est_seconds <= 15.0
    assert "Aim for 2 to 4 sentences" in llm.calls[0][1]


def test_writer_deadline_exceeded_gives_up_without_retry():
    from app.harness.deadline import Deadline

    class SlowLLM:
        calls = []

        async def __call__(self, schema, system, user):
            await asyncio.sleep(1.0)

    log = DecisionLog()
    s = state([LM], selected=LM, research=RESEARCH, tier="full", budget_s=20.0)
    config = {"configurable": {"deadline": Deadline.after(0.05)}}
    update = asyncio.run(make_writer_node(SlowLLM(), log)(s, config))
    assert update["script"] is None and update["feedback"] is None
    assert log.records[-1]["reason"] == "deadline_exceeded"
