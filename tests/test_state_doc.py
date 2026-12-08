"""设计文档中的数据模型必须与代码逐字段一致。

Week 2 文档第 4 节定义 Research / Citation / Script / TourState；Week 3 文档第 4.4 节新增调度器模型，
并重新给出 Script / TourState（只增不改）。同名模型以较新的文档为准。
"""

import re
from pathlib import Path

import pytest

from app.agents import state as state_module
from app.harness import models as harness_models

DOCS = Path(__file__).resolve().parents[1] / "docs"


def doc_models(path):
    """解析文档中的 `class X(BaseModel):` 代码块，返回 {类名: [字段名, ...]}。"""
    models, current = {}, None
    for line in path.read_text(encoding="utf-8").splitlines():
        m = re.match(r"class (\w+)\(BaseModel\):", line)
        if m:
            current = models.setdefault(m.group(1), [])
            continue
        if current is not None:
            f = re.match(r"\s{4}(\w+):", line)
            if f:
                current.append(f.group(1))
            elif not line.startswith(" "):
                current = None
    return models


MODELS = {**doc_models(DOCS / "week-2-design.md"), **doc_models(DOCS / "week-3-design.md")}


def code_model(name):
    for module in (state_module, harness_models):
        if hasattr(module, name):
            return getattr(module, name)
    raise AssertionError(f"{name} is documented but not defined in code")


def test_docs_declare_all_models():
    assert set(MODELS) == {
        "Research", "Citation", "Script", "TourState",
        "HarnessConfig", "Candidate", "ScheduleDecision", "Admission", "Utterance",
    }


@pytest.mark.parametrize("name", sorted(MODELS))
def test_fields_match_code(name):
    assert MODELS[name] == list(code_model(name).model_fields)
