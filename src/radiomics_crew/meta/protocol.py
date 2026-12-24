"""The review protocol: one YAML file that fixes every decision before the data are seen.

Nothing about a particular question lives in code. Eligibility, search concepts, outcomes, effect
measures, moderators and the synthesis plan all come from this file, so a new question needs a new
protocol and not a new release.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ..settings import settings
from .stats.effects import MEASURES

DATABASES = ("pubmed", "europepmc", "openalex", "semanticscholar", "arxiv")


class Strict(BaseModel):
    """A typo in a protocol must be an error, not a silently ignored line."""

    model_config = ConfigDict(extra="forbid")


class Framework(Strict):
    population: str
    index: str = Field(description="Method, model or pipeline choice under study")
    comparator: str = "none"
    outcome: str
    study_design: str = "any primary study"


class Criterion(Strict):
    id: str = Field(description="Short code, I1, I2... for inclusion and E1, E2... for exclusion")
    text: str


class Concept(Strict):
    name: str
    terms: list[str] = Field(description="Synonyms joined with OR. A trailing * truncates")
    mesh: list[str] = Field(default_factory=list, description="MeSH headings, used only in PubMed")


class Search(Strict):
    databases: list[str] = Field(default_factory=lambda: list(DATABASES))
    concepts: list[Concept] = Field(description="Joined with AND, so keep them to two or three")
    raw_queries: dict[str, str] = Field(
        default_factory=dict,
        description="Optional hand-written query per database; replaces the concepts there",
    )
    year_from: int | None = None
    year_to: int | None = None
    max_per_database: int = 2000
    seed_studies: list[str] = Field(
        default_factory=list, description="DOIs or PMIDs a good search must find; used to measure recall"
    )
    citation_chasing: bool = Field(default=True, description="Backward and forward, from included studies")

    @field_validator("databases")
    @classmethod
    def _known(cls, v: list[str]) -> list[str]:
        unknown = set(v) - set(DATABASES)
        if unknown:
            raise ValueError(f"unknown database(s) {sorted(unknown)}; available: {', '.join(DATABASES)}")
        return v


class Outcome(Strict):
    id: str = Field(description="Short snake_case code")
    name: str
    definition: str = Field(
        description="What counts, precisely enough for two people to extract the same number"
    )
    measure: str = Field(description="One of: " + ", ".join(MEASURES))
    primary: bool = False
    null_value: float | None = Field(
        default=None, description="Value meaning no effect (0.5 for AUC, 0 for a difference); empty if none"
    )
    higher_is: Literal["better", "worse", "neutral"] = "neutral"
    decision_threshold: float | None = Field(
        default=None, description="Value that would change practice, on the natural scale, fixed in advance"
    )
    unit_of_analysis: Literal["participants", "features", "studies"] = "participants"
    design_effect: float | None = Field(
        default=None,
        ge=1,
        description="Variance inflation for correlated units; default 10 when units are features",
    )
    paired_correlation: float = Field(default=0.5, ge=0, lt=1)

    @field_validator("measure")
    @classmethod
    def _measure(cls, v: str) -> str:
        if v not in MEASURES:
            raise ValueError(f"unknown measure '{v}'; available: {', '.join(MEASURES)}")
        return v

    @property
    def deff(self) -> float:
        if self.design_effect is not None:
            return self.design_effect
        return 10.0 if self.unit_of_analysis == "features" else 1.0


class ExtractionField(Strict):
    name: str
    description: str
    type: Literal["text", "category", "number"] = "text"
    values: list[str] = Field(default_factory=list, description="Allowed values when the type is category")


class Moderator(Strict):
    field: str = Field(description="Name of an extraction field or of a per-effect condition")
    type: Literal["category", "number"] = "category"
    rationale: str = ""


class Synthesis(Strict):
    min_studies: int = Field(
        default=3, ge=2, description="Below this the outcome is synthesised without pooling"
    )
    min_studies_per_moderator: int = Field(default=10, ge=4)
    min_studies_small_study_test: int = Field(default=10, ge=5)
    within_study_correlation: float = Field(default=0.6, ge=0, lt=1)
    confidence_level: float = Field(default=0.95, gt=0.5, lt=1)
    moderators: list[Moderator] = Field(default_factory=list)


class Protocol(Strict):
    title: str
    question: str
    review_type: Literal["reliability", "accuracy", "prediction", "comparison", "association", "prevalence"]
    rationale: str = ""
    framework: Framework
    include: list[Criterion]
    exclude: list[Criterion] = Field(default_factory=list)
    search: Search
    outcomes: list[Outcome]
    extraction_fields: list[ExtractionField] = Field(default_factory=list)
    pipeline_fields: bool = Field(
        default=True,
        description="Also extract the standard radiomics pipeline fields (knowledge/pipeline_fields.yaml)",
    )
    risk_of_bias: str = Field(
        default="", description="Instrument in knowledge/rob; empty picks one by review type"
    )
    quality_score: bool = Field(default=True, description="Also score METRICS where it applies")
    synthesis: Synthesis = Field(default_factory=Synthesis)
    registration: str = Field(default="", description="OSF or PROSPERO identifier")
    authors: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _coherent(self) -> Protocol:
        ids = [o.id for o in self.outcomes]
        if not ids:
            raise ValueError("a protocol needs at least one outcome")
        if len(ids) != len(set(ids)):
            raise ValueError("outcome ids must be unique")
        codes = [c.id for c in self.include + self.exclude]
        if not self.include or len(codes) != len(set(codes)):
            raise ValueError("criteria need unique ids, and at least one inclusion criterion")
        if not any(o.primary for o in self.outcomes):
            raise ValueError("mark at least one outcome as primary")
        if not self.search.concepts and not self.search.raw_queries:
            raise ValueError("the search needs concepts or raw queries")
        return self

    @property
    def rob_instrument(self) -> str:
        return (
            self.risk_of_bias
            or {
                "reliability": "reliability",
                "accuracy": "diagnostic_accuracy",
                "prediction": "prediction_model",
                "comparison": "method_comparison",
                "association": "prognostic_factor",
                "prevalence": "meta_research",
            }[self.review_type]
        )

    def all_fields(self) -> list[ExtractionField]:
        own = list(self.extraction_fields)
        if not self.pipeline_fields:
            return own
        raw = yaml.safe_load((settings.knowledge_dir / "pipeline_fields.yaml").read_text(encoding="utf-8"))
        names = {f.name for f in own}
        return own + [ExtractionField(**f) for f in raw if f["name"] not in names]

    def digest(self) -> str:
        """Fingerprint of the content, insensitive to comments and formatting."""
        blob = json.dumps(self.model_dump(), sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(blob.encode()).hexdigest()


def load_protocol(path: Path) -> Protocol:
    return Protocol.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


def dump_protocol(protocol: Protocol, path: Path) -> None:
    path.write_text(
        yaml.safe_dump(protocol.model_dump(), sort_keys=False, allow_unicode=True, width=100),
        encoding="utf-8",
    )


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
