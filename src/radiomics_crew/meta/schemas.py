"""What each agent returns. Lenient on format, strict on meaning: "0.83 " is a number, "about 0.8" is not."""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip().replace("\u2212", "-").replace("\u00b7", ".")
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", text):
        text = text.replace(",", "")
    if m := re.fullmatch(r"(-?\d*\.?\d+)\s*%", text):
        return float(m.group(1)) / 100
    return float(text) if re.fullmatch(r"-?\d*\.?\d+(e-?\d+)?", text, re.I) else None


def _string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return "; ".join(map(str, value))
    return str(value)


class Decision(BaseModel):
    record_id: str
    decision: Literal["include", "exclude", "unclear"]
    criterion: str = Field(default="", description="Id of the criterion that settles an exclusion")
    reason: str = ""

    @field_validator("decision", mode="before")
    @classmethod
    def _decision(cls, v: Any) -> str:
        word = re.split(r"\W", str(v).strip().lower() or "unclear")[0]
        return {"included": "include", "excluded": "exclude"}.get(
            word, word if word in {"include", "exclude"} else "unclear"
        )

    _s = field_validator("record_id", "criterion", "reason", mode="before")(_string)


class Decisions(BaseModel):
    decisions: list[Decision]


class Characteristic(BaseModel):
    field: str
    value: str
    quote: str = Field(default="", description="Verbatim passage that supports the value")
    _s = field_validator("field", "value", "quote", mode="before")(_string)


NUMERIC = (
    "value",
    "ci_low",
    "ci_high",
    "ci_level",
    "se",
    "sd",
    "n",
    "value2",
    "ci_low2",
    "ci_high2",
    "se2",
    "sd2",
    "n2",
    "se_diff",
    "diff_ci_low",
    "diff_ci_high",
    "events",
    "total",
    "raters",
    "n_pos",
    "n_neg",
    "tp",
    "fp",
    "fn",
    "tn",
)


class EffectData(BaseModel):
    outcome_id: str
    condition: str = Field(default="", description="What sets this effect apart from the others")
    feature: str = ""
    split: str = "not applicable"
    value: float | None = Field(default=None, description="Point estimate (first arm)")
    ci_low: float | None = None
    ci_high: float | None = None
    ci_level: float | None = Field(default=None, description="Confidence level if it is not 95")
    se: float | None = None
    sd: float | None = None
    n: float | None = Field(default=None, description="Sample size behind the estimate (first arm)")
    value2: float | None = Field(default=None, description="Second arm")
    ci_low2: float | None = None
    ci_high2: float | None = None
    se2: float | None = None
    sd2: float | None = None
    n2: float | None = None
    se_diff: float | None = Field(default=None, description="Reported SE of the difference")
    diff_ci_low: float | None = Field(default=None, description="Reported CI of the difference")
    diff_ci_high: float | None = None
    events: float | None = Field(default=None, description="Numerator of a proportion")
    total: float | None = Field(default=None, description="Denominator of a proportion")
    raters: float | None = Field(default=None, description="Repeated measurements per subject, for an ICC")
    n_pos: float | None = Field(default=None, description="Patients with the outcome")
    n_neg: float | None = Field(default=None, description="Patients without the outcome")
    tp: float | None = None
    fp: float | None = None
    fn: float | None = None
    tn: float | None = None
    spearman: bool | None = Field(default=None, description="true if a correlation is Spearman's")
    paired: bool | None = Field(
        default=None, description="true if both arms were measured on the same patients"
    )
    moderators: dict[str, str] = Field(default_factory=dict)
    quote: str = Field(default="", description="Verbatim passage or table row with the main numbers")
    n_quote: str = Field(default="", description="Verbatim passage with the sample sizes, if elsewhere")

    _n = field_validator(*NUMERIC, mode="before")(_number)
    _s = field_validator("outcome_id", "condition", "feature", "split", "quote", "n_quote", mode="before")(
        _string
    )

    @field_validator("moderators", mode="before")
    @classmethod
    def _mods(cls, v: Any) -> dict:
        if isinstance(v, list):  # some models write [{"field": ..., "value": ...}]
            v = {str(i.get("field")): i.get("value") for i in v if isinstance(i, dict) and i.get("field")}
        return (
            {str(k): _string(x) for k, x in v.items() if x not in (None, "")} if isinstance(v, dict) else {}
        )

    @field_validator("spearman", "paired", mode="before")
    @classmethod
    def _flag(cls, v: Any) -> bool | None:
        if isinstance(v, str):
            return {"true": True, "yes": True, "false": False, "no": False}.get(v.strip().lower())
        return v


class StudyData(BaseModel):
    characteristics: list[Characteristic] = Field(default_factory=list)
    effects: list[EffectData] = Field(default_factory=list)
    missing_outcomes: list[str] = Field(
        default_factory=list, description="'outcome_id: why it is not usable'"
    )

    @field_validator("missing_outcomes", mode="before")
    @classmethod
    def _list(cls, v: Any) -> list[str]:
        if isinstance(v, str):
            return [v] if v.strip() else []
        return [_string(x) for x in v or []]


ANSWERS = ("Y", "PY", "PN", "N", "NI", "NA")


class Answer(BaseModel):
    question_id: str
    answer: Literal["Y", "PY", "PN", "N", "NI", "NA"]
    reason: str = ""
    quote: str = ""

    @field_validator("answer", mode="before")
    @classmethod
    def _answer(cls, v: Any) -> str:
        text = str(v).strip().upper().replace("/", "")
        names = {
            "YES": "Y",
            "PROBABLY YES": "PY",
            "PROBABLY NO": "PN",
            "NO": "N",
            "NO INFORMATION": "NI",
            "NOT APPLICABLE": "NA",
            "UNCLEAR": "NI",
        }
        return names.get(text, text if text in ANSWERS else "NI")

    _s = field_validator("question_id", "reason", "quote", mode="before")(_string)


class MetricsAnswer(BaseModel):
    item: int
    met: Literal["yes", "no", "not applicable"]

    @field_validator("met", mode="before")
    @classmethod
    def _met(cls, v: Any) -> str:
        if isinstance(v, bool):
            return "yes" if v else "no"
        text = str(v).strip().lower()
        return (
            "not applicable"
            if text in {"na", "n/a", "not applicable"}
            else ("yes" if text == "yes" else "no")
        )


class RiskAnswers(BaseModel):
    answers: list[Answer]
    metrics: list[MetricsAnswer] = Field(default_factory=list)


class OutcomeText(BaseModel):
    outcome_id: str
    text: str


class Conclusions(BaseModel):
    answer: str
    by_outcome: list[OutcomeText] = Field(default_factory=list)
    heterogeneity: str = ""
    limitations_evidence: str = ""
    limitations_review: str = ""
    implications_practice: str = ""
    implications_research: str = ""

    _s = field_validator(
        "answer",
        "heterogeneity",
        "limitations_evidence",
        "limitations_review",
        "implications_practice",
        "implications_research",
        mode="before",
    )(_string)


class Problem(BaseModel):
    statement: str
    problem: str
    fix: str = ""


class Critique(BaseModel):
    problems: list[Problem] = Field(default_factory=list)
