"""A synthetic review with known answers, driven by scripted reviewers instead of a language model."""

from __future__ import annotations

import re

import pytest

from radiomics_crew.meta.records import Record
from radiomics_crew.meta.schemas import (
    Answer,
    Characteristic,
    Conclusions,
    Critique,
    Decision,
    Decisions,
    EffectData,
    MetricsAnswer,
    OutcomeText,
    RiskAnswers,
    StudyData,
)
from radiomics_crew.meta.workspace import Workspace

PROTOCOL = """
title: Repeatability of texture features
question: How repeatable are radiomic texture features on test-retest CT?
review_type: reliability
framework: {population: Adults, index: Texture features, outcome: Repeatability}
include:
  - {id: I1, text: Test-retest CT}
exclude:
  - {id: E1, text: Review article}
search:
  databases: [pubmed]
  concepts:
    - {name: radiomics, terms: ["radiomic*", "texture analysis"]}
    - {name: repeatability, terms: ["test-retest", "repeatab*"]}
  seed_studies: ["10.1000/s1", "10.1000/absent"]
  citation_chasing: false
outcomes:
  - id: icc
    name: Test-retest ICC
    definition: ICC per feature family
    measure: icc
    primary: true
    decision_threshold: 0.75
  - id: robust
    name: Share of robust features
    definition: Features with ICC of at least 0.75
    measure: proportion
    unit_of_analysis: features
synthesis:
  min_studies_per_moderator: 4
  moderators:
    - {field: modality, type: category}
    - {field: feature_family, type: category}
    - {field: n_participants, type: number}
"""

ICCS = [0.86, 0.79, 0.91, 0.70, 0.83, 0.88]
FIRST_ORDER = 0.06


def paper(i: int) -> str:
    """Study i, with a results table holding the values that must come out of the extraction."""
    n = 30 + 10 * i
    return (
        f"# Study {i}\n\n## Methods\n\nWe scanned {n} patients twice within one day on CT. Features were extracted "
        f"with PyRadiomics 3.0.\n\n## Results\n\n[TABLE] Table 2 Repeatability\nFamily | ICC | Robust\n"
        f"GLCM | {ICCS[i - 1]:.2f} | {60 + i}/80\nFirst order | {ICCS[i - 1] + FIRST_ORDER:.2f} | 17/18\n\n"
        + "Filler sentence about imaging. "
        * 60
    )


class Script:
    """Answers the way a competent but imperfect pair of reviewers would."""

    def __init__(self):
        self.calls: list[tuple[str, str | None]] = []

    def run(self, task, model, inputs, agent=None):
        self.calls.append((task, agent))
        return getattr(self, task)(inputs, agent)

    def screen_records(self, inputs, agent):
        out = []
        for rid, title in re.findall(r"record_id: (\S+)\ntitle: (.+)", inputs["records"]):
            decision = "include" if title.startswith("Study") else "exclude"
            if title.startswith("Study 6") and agent == "screener_strict":
                decision = "exclude"  # a disagreement for the adjudicator
            out.append(
                Decision(record_id=rid, decision=decision, criterion="E1" if decision == "exclude" else "")
            )
        return Decisions(decisions=out)

    def adjudicate_screening(self, inputs, agent):
        rid = re.search(r"record_id: (\S+)", inputs["records"])
        return Decisions(decisions=[Decision(record_id=rid.group(1) if rid else "", decision="include")])

    def screen_fulltext(self, inputs, agent):
        return Decisions(decisions=[Decision(record_id=inputs["record_id"], decision="include")])

    def extract_study(self, inputs, agent):
        i = int(re.search(r"# Study (\d+)", inputs["text"]).group(1))
        n = 30 + 10 * i
        icc = ICCS[i - 1]
        common = {"n": n, "raters": 2, "n_quote": f"We scanned {n} patients twice"}
        effects = [
            EffectData(outcome_id="icc", feature="GLCM", value=icc, quote=f"GLCM | {icc:.2f} | {60 + i}/80", **common),
            EffectData(outcome_id="icc", feature="First order", value=icc + FIRST_ORDER,
                       quote=f"First order | {icc + FIRST_ORDER:.2f} | 17/18", **common),
            EffectData(outcome_id="robust", feature="GLCM", events=60 + i, total=80,
                       quote=f"GLCM | {icc:.2f} | {60 + i}/80"),
        ]  # fmt: skip
        if i == 1:  # an invented result: right shape, no support in the paper
            effects.append(
                EffectData(outcome_id="icc", feature="GLSZM", value=0.99, n=n, quote="GLSZM ICC was 0.99")
            )
        if i == 2 and agent == "extractor_statistics":
            effects[0].value = 0.97  # misread a row
        return StudyData(
            characteristics=[
                Characteristic(
                    field="modality", value="CT" if i % 2 else "MRI", quote="twice within one day on CT"
                ),
                Characteristic(field="n_participants", value=str(n), quote=f"We scanned {n} patients"),
                Characteristic(field="public_datasets", value="RIDER" if i in (3, 4) else "none"),
                Characteristic(field="invented_field", value="x"),
            ],
            effects=effects,
        )

    def adjudicate_extraction(self, inputs, agent):
        return StudyData(
            effects=[EffectData(outcome_id="icc", feature="GLCM", value=0.79, n=50, raters=2,
                                quote="GLCM | 0.79 | 62/80", n_quote="We scanned 50 patients twice")]
        )  # fmt: skip

    def assess_risk(self, inputs, agent):
        ids = re.findall(r"^  (\d\.\d) ", inputs["questions"], re.M)
        bad = "# Study 4" in inputs["text"]
        return RiskAnswers(
            answers=[Answer(question_id=q, answer="N" if bad and q == "3.1" else "Y") for q in ids],
            metrics=[MetricsAnswer(item=1, met="yes")] if "METRICS" in inputs["metrics"] else [],
        )

    def adjudicate_risk(self, inputs, agent):
        return RiskAnswers(answers=[])

    def write_conclusions(self, inputs, agent):
        return Conclusions(
            answer="Texture features are probably repeatable [S001]. Repeatability was 12.34 in all studies.",
            by_outcome=[OutcomeText(outcome_id="icc", text="Certainty was limited.")],
            heterogeneity="As shown by [S999], results differ.",
        )

    def critique_conclusions(self, inputs, agent):
        return Critique()


@pytest.fixture
def script():
    return Script()


@pytest.fixture
def review(tmp_path, monkeypatch):
    """A locked review whose 'databases' return six eligible studies, a review article and duplicates."""
    from radiomics_crew.meta import screening, search

    ws = Workspace(tmp_path / "review").create()
    ws.path("protocol.yaml").write_text(PROTOCOL, encoding="utf-8")
    ws.lock()
    found = [
        Record(title=f"Study {i} on the repeatability of CT texture features in lung lesions", doi=f"10.1000/s{i}",
               abstract="We scanned patients twice.", authors=[f"Author{i} A", "Other B"], year=2020, sources=["pubmed"])
        for i in range(1, 7)
    ]  # fmt: skip
    found.append(
        Record(
            title="A narrative overview of radiomics", authors=["Someone C"], year=2021, sources=["pubmed"]
        )
    )
    found.append(
        Record(title="Study 1 (retracted twin)", doi="10.1000/r1", retracted=True, sources=["pubmed"])
    )
    found.append(found[0].model_copy())
    monkeypatch.setitem(search.CLIENTS, "pubmed", lambda query, spec, cap: (found, len(found)))

    def fake_retrieve(ws, record):
        i = int(re.search(r"Study (\d)", record.title).group(1))
        ws.path("fulltext", f"{record.record_id}.txt").write_text(paper(i), encoding="utf-8")
        return {"record_id": record.record_id, "status": "retrieved", "source": "test", "detail": ""}

    monkeypatch.setattr(screening, "retrieve", fake_retrieve)
    return ws
