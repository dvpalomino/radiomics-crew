"""Runtime settings, loaded from environment (.env) with sane defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Settings:
    """Central configuration object. Never hardcode keys in code."""

    model: str = field(default_factory=lambda: os.getenv("RC_MODEL", "gpt-4o-mini"))
    manager_model: str = field(
        default_factory=lambda: os.getenv("RC_MANAGER_MODEL", os.getenv("RC_MODEL", "gpt-4o"))
    )
    # None (RC_TEMPERATURE=off) omits the parameter entirely — required for models that reject
    # it. Any numeric value is passed through as before.
    temperature: float | None = field(
        default_factory=lambda: (
            None
            if os.getenv("RC_TEMPERATURE", "0.2").lower() in {"off", "none", ""}
            else float(os.getenv("RC_TEMPERATURE", "0.2"))
        )
    )
    max_papers: int = field(default_factory=lambda: int(os.getenv("RC_MAX_PAPERS", "25")))

    # Off by default. crewAI's memory needs an embedder, and its default embedder is OpenAI's —
    # so leaving this on silently makes an OPENAI_API_KEY mandatory even for an Anthropic-only
    # or fully local setup. Little is lost: `cache=True` still prevents refetching, and every
    # task declares its upstream `context` explicitly, which is what actually carries the chain.
    use_memory: bool = field(default_factory=lambda: os.getenv("RC_MEMORY", "false").lower() == "true")

    # The writer emits a long structured report as one JSON object; the default provider ceiling
    # truncates it mid-object. 8192 fits the full report with headroom.
    max_output_tokens: int = field(default_factory=lambda: int(os.getenv("RC_MAX_OUTPUT_TOKENS", "8192")))

    # NCBI E-utilities is happier (and faster) with an identified caller.
    ncbi_email: str | None = field(default_factory=lambda: os.getenv("NCBI_EMAIL") or None)
    ncbi_api_key: str | None = field(default_factory=lambda: os.getenv("NCBI_API_KEY") or None)

    # meta: a second model for the second reviewer makes the two readings less alike
    second_model: str | None = field(default_factory=lambda: os.getenv("RC_SECOND_MODEL") or None)
    openalex_api_key: str | None = field(default_factory=lambda: os.getenv("OPENALEX_API_KEY") or None)
    s2_api_key: str | None = field(default_factory=lambda: os.getenv("S2_API_KEY") or None)
    unpaywall_email: str | None = field(default_factory=lambda: os.getenv("UNPAYWALL_EMAIL") or None)
    workers: int = field(default_factory=lambda: max(1, int(os.getenv("RC_WORKERS", "4"))))
    max_fulltext_chars: int = field(default_factory=lambda: int(os.getenv("RC_MAX_FULLTEXT_CHARS", "120000")))

    config_dir: Path = field(default_factory=lambda: ROOT / "config")
    knowledge_dir: Path = field(default_factory=lambda: ROOT / "knowledge")
    output_dir: Path = field(default_factory=lambda: ROOT / "outputs")

    def ensure_dirs(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
